import pytest
from fakes import FakeClock, FakeKAPI, FakeRunner
from helpers import fixture

from krakenui.hub import Hub
from krakenui.kraken import KrakenClient
from krakenui.public_feed import CandleSync, PublicFeed
from krakenui.store import Store

T0 = 1766700000  # 22:00


@pytest.fixture(name="env")
def fixture_env():
    clock = FakeClock()
    kapi = FakeKAPI(
        {
            "AssetPairs": [fixture("rest_asset_pairs.json")],
            "OHLC": [fixture("rest_ohlc.json")],
        }
    )
    store = Store(":memory:")
    client = KrakenClient(store, kapi, clock=clock, sleep=clock.sleep)
    client.load_pairs()
    hub = Hub()
    sync = CandleSync(client, store)
    runner = FakeRunner()
    statuses = []
    feed = PublicFeed(
        client,
        store,
        hub,
        sync,
        statuses.append,
        reconcile_minutes=10,
        clock=clock,
        runner=runner,
    )
    yield feed, runner, store, hub, clock, kapi
    store.close()


def drain(client):
    out = []
    while not client.queue.empty():
        out.append(client.queue.get_nowait())
    return out


def stored_times(store):
    return [r[0] for r in store.candles("XXBTZUSD", 1, limit=100)]


def test_subscribe_on_first_viewer_only(env):
    feed, runner, *_ = env
    feed.add_viewer("XXBTZUSD", 1)
    feed.add_viewer("XXBTZUSD", 1)
    assert runner.sent == [
        {
            "method": "subscribe",
            "params": {
                "channel": "ohlc",
                "symbol": ["BTC/USD"],
                "interval": 1,
                "snapshot": True,
            },
        }
    ]


def test_unsubscribe_after_grace_period(env):
    feed, runner, _, _, clock, _ = env
    feed.add_viewer("XXBTZUSD", 1)
    feed.add_viewer("XXBTZUSD", 1)
    feed.remove_viewer("XXBTZUSD", 1)
    feed.remove_viewer("XXBTZUSD", 1)
    clock.now += 59
    feed.tick()
    assert len(runner.sent) == 1
    clock.now += 1
    feed.tick()
    assert runner.sent[-1]["method"] == "unsubscribe"
    assert runner.sent[-1]["params"]["symbol"] == ["BTC/USD"]


def test_quick_switch_back_keeps_subscription(env):
    feed, runner, _, _, clock, _ = env
    feed.add_viewer("XXBTZUSD", 1)
    feed.remove_viewer("XXBTZUSD", 1)
    clock.now += 30
    feed.add_viewer("XXBTZUSD", 1)
    clock.now += 60
    feed.tick()
    assert [m["method"] for m in runner.sent] == ["subscribe"]


def test_resubscribe_on_reconnect(env):
    feed, runner, *_ = env
    runner.connected = False
    feed.add_viewer("XXBTZUSD", 1)
    feed.add_viewer("XETHZUSD", 1)
    runner.connected = True
    feed.on_open(runner, reconnect=False)
    assert runner.sent[0]["params"]["channel"] == "instrument"
    assert sorted(runner.sent[1]["params"]["symbol"]) == [
        "BTC/USD",
        "ETH/USD",
    ]


def test_candle_completed_when_interval_moves_on(env):
    feed, runner, store, hub, _, _ = env
    client = hub.subscribe("XXBTZUSD", 1)
    feed.add_viewer("XXBTZUSD", 1)
    msgs = fixture("ws_ohlc.json")
    feed.on_message(runner, msgs["snapshot"])
    # snapshot: the older two are complete, the newest is forming
    assert stored_times(store) == [T0, T0 + 60]
    assert feed.forming_candle("XXBTZUSD", 1)[0] == T0 + 120
    # only the forming candle is sent to the page
    assert [d["time"] for _, d in drain(client)] == [T0 + 120]
    feed.on_message(runner, msgs["updates"][0])
    assert stored_times(store) == [T0, T0 + 60]  # forming not stored
    [(event, data)] = drain(client)
    assert event == "candle" and data["close"] == 64170.0
    feed.on_message(runner, msgs["updates"][1])
    assert stored_times(store) == [T0, T0 + 60, T0 + 120]
    assert store.candles("XXBTZUSD", 1, limit=9)[-1][4] == 64170.0
    assert drain(client)[0][1]["time"] == T0 + 180


def test_unsubscribed_candles_ignored(env):
    feed, runner, store, _, _, _ = env
    feed.on_message(runner, fixture("ws_ohlc.json")["snapshot"])
    assert stored_times(store) == []


def test_older_update_ignored(env):
    feed, runner, store, _, _, _ = env
    feed.add_viewer("XXBTZUSD", 1)
    msgs = fixture("ws_ohlc.json")
    feed.on_message(runner, msgs["updates"][1])
    feed.on_message(runner, msgs["updates"][0])
    assert feed.forming_candle("XXBTZUSD", 1)[0] == T0 + 180
    assert stored_times(store) == []


def test_rest_sync_overwrites_ws_and_skips_forming(env):
    feed, runner, store, _, _, kapi = env
    feed.add_viewer("XXBTZUSD", 1)
    feed.on_message(runner, fixture("ws_ohlc.json")["snapshot"])
    feed.sync.sync("XXBTZUSD", 1)
    # REST: 22:00 and 22:01 complete (<= last), 22:02 forming
    assert stored_times(store) == [T0, T0 + 60]
    assert feed.sync.forming_candle("XXBTZUSD", 1)[0] == T0 + 120
    assert store.get_state("ohlc:XXBTZUSD:1") == T0 + 60
    # a restart fetches only what's new
    feed.sync.sync("XXBTZUSD", 1)
    assert kapi.calls[-1][1]["since"] == T0 + 60


def test_reconcile_every_10_minutes(env):
    feed, _, _, _, clock, kapi = env
    feed.add_viewer("XXBTZUSD", 1)
    clock.now += 599
    feed.tick()
    assert "OHLC" not in kapi.methods()
    clock.now += 1
    feed.tick()
    assert kapi.methods().count("OHLC") == 1


def test_catch_up_after_reconnect(env, monkeypatch):
    feed, runner, _, _, _, kapi = env
    started = []

    class NowThread:
        def __init__(self, target, daemon):
            del daemon
            started.append(target)

        def start(self):
            started[-1]()

    monkeypatch.setattr("krakenui.public_feed.threading.Thread", NowThread)
    feed.add_viewer("XXBTZUSD", 1)
    feed.on_open(runner, reconnect=False)
    assert "OHLC" not in kapi.methods()
    feed.on_open(runner, reconnect=True)
    assert kapi.methods().count("OHLC") == 1


def test_instrument_snapshot_sets_symbols(env):
    feed, runner, *_ = env
    feed.on_message(runner, fixture("ws_instrument.json"))
    assert feed.client.pair("OLDUSD").ws_symbol is None

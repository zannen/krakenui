import pytest
from fakes import FakeClock, FakeKAPI, FakeRunner, err, ok
from helpers import fixture

from krakenui.hub import Hub
from krakenui.kraken import KrakenClient
from krakenui.orders import from_rest
from krakenui.private_feed import PrivateFeed
from krakenui.store import Store
from krakenui.ws import FatalError

BTC = "XXBTZUSD"
FILLED = "OAAAAA-BBBBB-CCCCC1"


@pytest.fixture(name="env")
def fixture_env(monkeypatch):
    clock = FakeClock()
    kapi = FakeKAPI(
        {
            "AssetPairs": [fixture("rest_asset_pairs.json")],
            "GetWebSocketsToken": [ok({"token": "tok", "expires": 900})],
            "OpenOrders": [ok({"open": {}})],
        }
    )
    store = Store(":memory:")
    client = KrakenClient(store, kapi, clock=clock, sleep=clock.sleep)
    client.load_pairs()
    hub = Hub()
    runner = FakeRunner()
    feed = PrivateFeed(
        client,
        store,
        hub,
        lambda s: None,
        lambda p: None,
        clock=clock,
        runner=runner,
    )

    class NowThread:
        def __init__(self, target, daemon):
            del daemon
            self.target = target

        def start(self):
            self.target()

    monkeypatch.setattr("krakenui.private_feed.threading.Thread", NowThread)
    yield feed, runner, store, hub, clock, kapi
    store.close()


def drain(client):
    out = []
    while not client.queue.empty():
        out.append(client.queue.get_nowait())
    return out


def rest_record():
    closed = fixture("rest_closed_orders.json")["result"]["closed"]
    return {FILLED: closed[FILLED]}


def test_subscribes_with_token(env):
    feed, runner, *_ = env
    feed.on_open(runner, reconnect=False)
    assert runner.sent == [
        {
            "method": "subscribe",
            "params": {
                "channel": "executions",
                "token": "tok",
                "snap_orders": True,
                "snap_trades": False,
            },
        }
    ]


def test_token_permission_error_is_fatal(env):
    feed, runner, _, _, _, kapi = env
    kapi.replies["GetWebSocketsToken"] = [err("EGeneral:Permission denied")]
    with pytest.raises(FatalError) as e:
        feed.on_open(runner, reconnect=False)
    assert e.value.problems == ["missing_websocket_permission"]


def test_subscribe_permission_error_is_fatal(env):
    feed, runner, *_ = env
    msg = {
        "method": "subscribe",
        "success": False,
        "error": "EGeneral:Permission denied",
    }
    with pytest.raises(FatalError):
        feed.on_message(runner, msg)


def test_snapshot_replaces_open_orders(env):
    feed, runner, _, hub, _, _ = env
    btc = hub.subscribe(BTC, 1)
    feed.on_message(runner, fixture("ws_executions.json")["snapshot"])
    ids = [o["id"] for o in feed.open_for(BTC)]
    assert ids == ["OSNAP1-AAAAA-BBBBB1"]  # the market order is left out
    assert [o["id"] for o in feed.open_for("XETHZUSD")] == [
        "OSNAP1-AAAAA-BBBBB2"
    ]
    [(event, data)] = drain(btc)
    assert event == "orders" and data["closed"] == []
    # a second snapshot replaces the first
    empty = {"channel": "executions", "type": "snapshot", "data": []}
    feed.on_message(runner, empty)
    assert feed.open_for(BTC) == []
    assert drain(btc)[0][1]["open"] == []


def test_fill_moves_order_to_closed(env):
    feed, runner, store, hub, _, _ = env
    btc = hub.subscribe(BTC, 1)
    msgs = fixture("ws_executions.json")["fill"]
    for msg in msgs[:3]:
        feed.on_message(runner, msg)
    [o] = feed.open_for(BTC)
    assert o["vol_exec"] == 0.02
    drain(btc)
    for msg in msgs[3:]:
        feed.on_message(runner, msg)
    assert feed.open_for(BTC) == []
    [stored] = store.closed_orders(BTC, 0)
    assert stored.price == 64248.0 and stored.closetm == 1766703600.5
    assert store.order_source(FILLED) == "ws"
    events = drain(btc)
    closed = [c["id"] for _, d in events for c in d["closed"]]
    assert closed == [FILLED]
    assert feed.pending == [FILLED]


def test_cancel_without_fill_not_shown(env):
    feed, runner, store, hub, _, _ = env
    feed.on_message(runner, fixture("ws_executions.json")["snapshot"])
    btc = hub.subscribe(BTC, 1)
    for msg in fixture("ws_executions.json")["cancel_unfilled"]:
        feed.on_message(runner, msg)
    [(_, data)] = drain(btc)
    assert data == {"open": [], "closed": []}
    # stored anyway: the display rules are applied when reading
    assert store.closed_orders(BTC, 0)[0].status == "canceled"


def test_query_orders_batch(env):
    feed, runner, store, hub, clock, kapi = env
    kapi.add("QueryOrders", ok(rest_record()))
    for msg in fixture("ws_executions.json")["fill"]:
        feed.on_message(runner, msg)
    btc = hub.subscribe(BTC, 1)
    clock.now += 4
    feed.tick()
    assert "QueryOrders" not in kapi.methods()
    clock.now += 1
    feed.tick()
    assert kapi.calls[-1] == ("QueryOrders", {"txid": FILLED})
    assert store.order_source(FILLED) == "rest"
    assert feed.pending == []
    assert drain(btc)[0][1]["closed"][0]["id"] == FILLED


def test_query_orders_sent_at_once_with_50(env):
    feed, _, _, _, _, kapi = env
    kapi.add("QueryOrders", ok({}))
    with feed.lock:
        for i in range(50):
            feed._queue(f"O{i}")  # pylint: disable=protected-access
    feed.tick()
    assert len(kapi.calls[-1][1]["txid"].split(",")) == 50


def test_query_orders_failure_retried(env):
    feed, _, _, _, clock, kapi = env
    kapi.add("QueryOrders", err("EService:Unavailable"), ok({}))
    with feed.lock:
        feed._queue("O1")  # pylint: disable=protected-access
    clock.now += 5
    feed.tick()
    assert feed.pending == ["O1"]
    clock.now += 5
    feed.tick()
    assert feed.pending == []


def test_catch_up_on_connect(env):
    feed, runner, store, _, _, kapi = env
    closed = fixture("rest_closed_orders.json")
    kapi.add("ClosedOrders", closed)
    # nothing stored yet: the backfill's job
    feed.on_open(runner, reconnect=False)
    assert "ClosedOrders" not in kapi.methods()
    rec = closed["result"]["closed"][FILLED]
    store.upsert_orders(
        [(from_rest(FILLED, rec, feed.client.resolve), rec)], "rest"
    )
    feed.on_open(runner, reconnect=True)
    method, data = kapi.calls[-1]
    assert method == "ClosedOrders"
    assert data["start"] == int(1766703600.5 - 300)
    assert len(store.closed_orders("XETHZUSD", 0)) == 1


def test_snapshot_open_times_from_rest(env):
    feed, runner, _, hub, _, kapi = env
    kapi.replies["OpenOrders"] = [
        ok(
            {
                "open": {
                    "OSNAP1-AAAAA-BBBBB1": {"opentm": 1798100000.25},
                    "OGONE0-AAAAA-BBBBB0": {"opentm": 1798000000.0},
                }
            }
        )
    ]
    btc = hub.subscribe(BTC, 1)
    feed.on_message(runner, fixture("ws_executions.json")["snapshot"])
    [order] = feed.open_for(BTC)
    assert order["opentm"] == 1798100000.25
    events = drain(btc)
    assert events[-1][1]["open"][0]["opentm"] == 1798100000.25
    # later events keep the REST time
    feed.on_message(
        runner,
        {
            "channel": "executions",
            "type": "update",
            "data": [
                {
                    "order_id": "OSNAP1-AAAAA-BBBBB1",
                    "exec_type": "amended",
                    "limit_price": 49000.0,
                    "timestamp": "2026-12-26T09:00:00Z",
                }
            ],
        },
    )
    [order] = feed.open_for(BTC)
    assert order["price"] == 49000.0 and order["opentm"] == 1798100000.25


def test_snapshot_open_times_rest_failure_keeps_ws_time(env):
    feed, runner, _, _, _, kapi = env
    kapi.replies["OpenOrders"] = [err("EGeneral:Permission denied")]
    feed.on_message(runner, fixture("ws_executions.json")["snapshot"])
    [order] = feed.open_for(BTC)
    assert order["opentm"] == pytest.approx(1798192800.123456)


def test_catch_up_retries_until_done(env):
    feed, _, store, _, clock, kapi = env
    closed = fixture("rest_closed_orders.json")
    rec = closed["result"]["closed"][FILLED]
    store.upsert_orders(
        [(from_rest(FILLED, rec, feed.client.resolve), rec)], "rest"
    )
    kapi.add(
        "ClosedOrders",
        err("EAPI:Rate limit exceeded"),
        err("EService:Unavailable"),
        closed,
    )
    waits = []

    def wait(seconds):
        waits.append(seconds)
        clock.now += seconds
        return False

    feed.wait = wait
    feed.catch_up()
    assert waits == [5.0, 30]
    assert len(store.closed_orders("XETHZUSD", 0)) == 1


def test_catch_up_stops_when_superseded(env):
    feed, _, store, _, _, kapi = env
    rec = fixture("rest_closed_orders.json")["result"]["closed"][FILLED]
    store.upsert_orders(
        [(from_rest(FILLED, rec, feed.client.resolve), rec)], "rest"
    )
    kapi.add("ClosedOrders", err("EService:Unavailable"))

    def wait(_):
        feed.catch_up_generation += 1  # a newer connection started
        return False

    feed.wait = wait
    feed.catch_up()
    assert kapi.methods().count("ClosedOrders") == 1

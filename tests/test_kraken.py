import pytest
import requests
from fakes import FakeClock, FakeKAPI, err, ok
from helpers import fixture

from krakenui.errors import APIError, RateLimitedError, UnreachableError
from krakenui.kraken import KrakenClient
from krakenui.store import Store


@pytest.fixture(name="clock")
def fixture_clock():
    return FakeClock()


@pytest.fixture(name="kapi")
def fixture_kapi():
    return FakeKAPI({"AssetPairs": [fixture("rest_asset_pairs.json")]})


@pytest.fixture(name="client")
def fixture_client(kapi, clock):
    store = Store(":memory:")
    c = KrakenClient(
        store,
        kapi,
        cache_seconds=15,
        clock=clock,
        sleep=clock.sleep,
        wall=lambda: 1_700_000_000 + clock.now,
    )
    yield c
    store.close()


def test_ohlc_parsed_and_cached(client, kapi, clock):
    kapi.add("OHLC", fixture("rest_ohlc.json"))
    rows, last = client.ohlc("XXBTZUSD", 1)
    assert last == 1766700060
    assert rows[0] == (
        1766700000,
        64000.0,
        64100.0,
        63900.0,
        64050.0,
        64010.0,
        1.5,
        40,
    )
    client.ohlc("XXBTZUSD", 1)
    assert kapi.methods().count("OHLC") == 1
    clock.now += 16
    client.ohlc("XXBTZUSD", 1)
    assert kapi.methods().count("OHLC") == 2
    # different parameters aren't shared
    client.ohlc("XXBTZUSD", 1, since=5)
    assert kapi.methods().count("OHLC") == 3
    assert kapi.calls[-1][1] == {
        "pair": "XXBTZUSD",
        "interval": 1,
        "since": 5,
    }


def test_errors_unwrapped(client, kapi):
    kapi.add("OpenOrders", err("EGeneral:Permission denied"))
    with pytest.raises(APIError) as e:
        client.open_orders()
    assert e.value.errors == ["EGeneral:Permission denied"]


def test_network_failure(client, kapi):
    kapi.add("OpenOrders", requests.ConnectionError("down"))
    with pytest.raises(UnreachableError):
        client.open_orders()


def test_rate_limit_backoff(client, kapi, clock):
    seen = []
    client.on_rate_limit = seen.append
    kapi.add(
        "OHLC",
        err("EAPI:Rate limit exceeded"),
        err("EAPI:Rate limit exceeded"),
        fixture("rest_ohlc.json"),
    )
    with pytest.raises(RateLimitedError):
        client.ohlc("XXBTZUSD", 1)
    assert seen == [True] and client.rate_limited
    # while backing off, Kraken isn't asked at all
    with pytest.raises(RateLimitedError):
        client.ohlc("XXBTZUSD", 1)
    assert kapi.methods().count("OHLC") == 1
    clock.now += 5
    with pytest.raises(RateLimitedError) as e:
        client.ohlc("XXBTZUSD", 1)
    assert e.value.retry_in == 10  # doubled
    clock.now += 10
    client.ohlc("XXBTZUSD", 1)
    assert seen == [True, True, False]
    assert not client.rate_limited


def test_backoff_capped(client, kapi, clock):
    kapi.add("OHLC", err("EAPI:Rate limit exceeded"))
    waits = []
    for _ in range(8):
        with pytest.raises(RateLimitedError) as e:
            client.ohlc("XXBTZUSD", 1)
        waits.append(e.value.retry_in)
        clock.now += e.value.retry_in
    assert waits == [5, 10, 20, 40, 80, 120, 120, 120]


def test_private_calls_paced(client, kapi, clock):
    kapi.add("ClosedOrders", ok({"closed": {}, "count": 0}))
    for _ in range(7):
        client.closed_orders()
    assert not clock.slept  # 14 of 15
    client.closed_orders()
    assert clock.slept == [pytest.approx(1 / 0.33)]
    # the counter goes down with time
    clock.now += 100
    clock.slept.clear()
    client.closed_orders()
    assert not clock.slept


def test_pairs_mapping(client):
    client.load_pairs()
    assert client.resolve("XBTUSD") == "XXBTZUSD"
    assert client.resolve("XBT/USD") == "XXBTZUSD"
    assert client.resolve("XXBTZUSD") == "XXBTZUSD"
    # before the instrument channel answers, v2 symbols are guessed
    assert client.resolve("BTC/USD") == "XXBTZUSD"
    assert client.resolve("DOGE/USD") == "XDGUSD"
    assert client.resolve("XBTUSD.d") is None  # no wsname


def test_pairs_from_instruments(client):
    client.load_pairs()
    client.set_instruments(fixture("ws_instrument.json")["data"]["pairs"])
    assert client.pair("BTC/USD").altname == "XBTUSD"
    assert client.pair("DOGE/USD").pair_id == "XDGUSD"
    # no v2 symbol: left out of the dropdown, but still known by name
    names = sorted(p.altname for p in client.chart_pairs())
    assert names == ["ETHUSD", "XBTUSD", "XDGUSD"]
    assert client.pair("OLDUSD").ws_symbol is None


def test_pairs_stored_and_reused(client, kapi, clock):
    client.load_pairs()
    client.set_instruments(fixture("ws_instrument.json")["data"]["pairs"])
    other = KrakenClient(
        client.store,
        kapi,
        clock=clock,
        wall=lambda: 1_700_000_000 + clock.now + 3600,
    )
    other.load_pairs()
    assert kapi.methods().count("AssetPairs") == 1
    assert other.pair("BTC/USD").pair_decimals == 1
    assert other.pair("OLDUSD").ws_symbol is None
    # more than a day later, refreshed
    later = KrakenClient(
        client.store,
        kapi,
        clock=clock,
        wall=lambda: 1_700_000_000 + clock.now + 90000,
    )
    later.load_pairs()
    assert kapi.methods().count("AssetPairs") == 2


def test_pairs_stale_kept_when_unreachable(client, kapi, clock):
    client.load_pairs()
    kapi.replies["AssetPairs"] = [requests.ConnectionError("down")]
    later = KrakenClient(
        client.store,
        kapi,
        clock=clock,
        wall=lambda: 1_700_000_000 + clock.now + 90000,
    )
    later.load_pairs()
    assert later.resolve("XBTUSD") == "XXBTZUSD"

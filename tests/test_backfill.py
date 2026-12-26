import pytest
import requests
from fakes import FakeClock, FakeKAPI, err, ok
from helpers import fixture

from krakenui.backfill import STATE_KEY, Backfill
from krakenui.kraken import KrakenClient
from krakenui.store import Store


def page(start, n, count):
    rec = fixture("rest_closed_orders.json")["result"]["closed"][
        "OAAAAA-BBBBB-CCCCC1"
    ]
    return ok(
        {
            "closed": {f"O{i:05d}": rec for i in range(start, start + n)},
            "count": count,
        }
    )


@pytest.fixture(name="env")
def fixture_env():
    clock = FakeClock()
    kapi = FakeKAPI({"AssetPairs": [fixture("rest_asset_pairs.json")]})
    store = Store(":memory:")
    client = KrakenClient(store, kapi, clock=clock, sleep=clock.sleep)
    client.load_pairs()
    running, found, waits = [], [], []

    def wait(seconds):
        waits.append(seconds)
        clock.now += seconds
        return False

    backfill = Backfill(
        client, store, running.append, found.extend, wait=wait
    )
    yield backfill, kapi, store, clock, running, found, waits
    store.close()


def test_fetches_all_pages(env):
    backfill, kapi, store, _, running, found, _ = env
    kapi.add("ClosedOrders", page(0, 50, 120), page(50, 50, 120))
    kapi.add("ClosedOrders", page(100, 20, 120))
    backfill.run()
    offsets = [d["ofs"] for m, d in kapi.calls if m == "ClosedOrders"]
    assert offsets == [0, 50, 100]
    assert len(store.closed_orders("XXBTZUSD", 0)) == 120
    assert len(found) == 120
    assert running == [True, False]
    assert backfill.done


def test_resumes_from_saved_offset(env):
    backfill, kapi, store, _, _, _, _ = env
    store.set_state(STATE_KEY, {"ofs": 100, "done": False})
    kapi.add("ClosedOrders", page(100, 20, 120))
    backfill.run()
    assert kapi.calls[-1] == ("ClosedOrders", {"ofs": 100})
    assert backfill.done


def test_done_does_nothing(env):
    backfill, kapi, store, _, running, _, _ = env
    store.set_state(STATE_KEY, {"ofs": 120, "done": True})
    backfill.run()
    assert "ClosedOrders" not in kapi.methods()
    assert not running


def test_respects_rate_limit(env):
    backfill, kapi, _, clock, _, _, _ = env
    pages = [page(i * 50, 50, 500) for i in range(10)]
    kapi.add("ClosedOrders", *pages)
    backfill.run()
    # 2 points a page of a 15-point counter going down by 0.33/s: after
    # 7 pages, the client waits until there's room for the next page
    assert clock.slept == [
        pytest.approx(1 / 0.33),
        pytest.approx(2 / 0.33),
        pytest.approx(2 / 0.33),
    ]


def test_retries_after_errors(env):
    backfill, kapi, _, _, _, _, waits = env
    kapi.add(
        "ClosedOrders",
        requests.ConnectionError("down"),
        err("EAPI:Rate limit exceeded"),
        page(0, 10, 10),
    )
    backfill.run()
    assert waits == [30, 5]
    assert backfill.done

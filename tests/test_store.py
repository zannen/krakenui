import os
import stat

import pytest

from krakenui.orders import Order
from krakenui.store import Store, with_gaps


@pytest.fixture(name="store")
def fixture_store():
    s = Store(":memory:")
    yield s
    s.close()


def candle(t, close=1.0):
    return (t, 1.0, 2.0, 0.5, close, 1.1, 10.0, 3)


def order(txid, closetm, vol_exec=1.0, price=100.0, pair="XXBTZUSD"):
    return Order(
        id=txid,
        pair=pair,
        side="buy",
        ordertype="limit",
        price=price,
        price2=None,
        volume=1.0,
        vol_exec=vol_exec,
        status="closed",
        opentm=closetm - 60,
        closetm=closetm,
    )


def test_memory_stores_are_separate():
    a, b = Store(":memory:"), Store(":memory:")
    a.set_state("k", 1)
    assert b.get_state("k") is None
    a.close()
    b.close()


def test_file_permissions(tmp_path):
    path = tmp_path / "sub" / "krakenui.db"
    s = Store(str(path))
    s.set_state("k", 1)
    s.close()
    assert stat.S_IMODE(os.stat(path).st_mode) == 0o600
    assert stat.S_IMODE(os.stat(path.parent).st_mode) == 0o700
    # reopening keeps the data and doesn't migrate again
    s = Store(str(path))
    assert s.get_state("k") == 1
    s.close()


def test_candles_newest_first_limit(store):
    store.upsert_candles("P", 1, [candle(t * 60) for t in range(10)], "rest")
    rows = store.candles("P", 1, limit=3)
    assert [r[0] for r in rows] == [420, 480, 540]
    rows = store.candles("P", 1, limit=3, before=300)
    assert [r[0] for r in rows] == [120, 180, 240]
    rows = store.candles("P", 1, limit=3, after=300)
    assert [r[0] for r in rows] == [300, 360, 420]
    assert store.candle_time_near("P", 1, 120, older=True) == 60
    assert store.candle_time_near("P", 1, 120, older=False) == 180
    assert store.candle_time_near("P", 1, 0, older=True) is None


def test_rest_overwrites_ws(store):
    store.upsert_candles("P", 1, [candle(60, close=5.0)], "ws")
    store.upsert_candles("P", 1, [candle(60, close=6.0)], "rest")
    assert store.candles("P", 1, limit=5)[0][4] == 6.0
    # and a WebSocket candle doesn't replace a REST one
    store.upsert_candles("P", 1, [candle(60, close=7.0)], "ws")
    assert store.candles("P", 1, limit=5)[0][4] == 6.0


def test_candles_kept_per_pair_and_interval(store):
    store.upsert_candles("P", 1, [candle(60)], "rest")
    store.upsert_candles("P", 5, [candle(300)], "rest")
    store.upsert_candles("Q", 1, [candle(120)], "rest")
    assert [r[0] for r in store.candles("P", 1, limit=9)] == [60]


def test_orders_ws_then_rest(store):
    store.upsert_orders([(order("O1", 1000.0, price=99.0), {"a": 1})], "ws")
    assert store.order_source("O1") == "ws"
    store.upsert_orders([(order("O1", 1000.5, price=100.0), {"b": 1})], "rest")
    [o] = store.closed_orders("XXBTZUSD", 0)
    assert o.price == 100.0 and o.closetm == 1000.5
    assert store.order_source("O1") == "rest"
    store.upsert_orders([(order("O1", 1000.0, price=1.0), {})], "ws")
    assert store.closed_orders("XXBTZUSD", 0)[0].price == 100.0


def test_orders_range_and_newest(store):
    store.upsert_orders(
        [
            (order("O1", 1000.0), {}),
            (order("O2", 2000.0), {}),
            (order("O3", 3000.0, vol_exec=0.0), {}),
            (order("O4", 2500.0, pair="XETHZUSD"), {}),
        ],
        "rest",
    )
    ids = [o.id for o in store.closed_orders("XXBTZUSD", 1500, 3500)]
    assert ids == ["O2", "O3"]
    assert [o.id for o in store.closed_orders("XXBTZUSD", 0, 2000)] == [
        "O1"
    ]
    assert store.newest_closetm() == 3000.0
    assert store.pairs_with_orders(2200) == {"XETHZUSD"}


def test_state_roundtrip(store):
    assert store.get_state("x", {"d": 1}) == {"d": 1}
    store.set_state("x", {"ofs": 50})
    assert store.get_state("x") == {"ofs": 50}


def test_asset_pairs(store):
    assert store.load_asset_pairs() == ([], None)
    pair = {
        "pair_id": "XXBTZUSD",
        "altname": "XBTUSD",
        "wsname": "XBT/USD",
        "ws_symbol": "BTC/USD",
        "raw": {"pair_decimals": 1},
    }
    store.save_asset_pairs([pair], 1234)
    assert store.load_asset_pairs() == ([pair], 1234)


def test_gaps_marked():
    rows = [{"time": t, "open": 1} for t in (0, 60, 120, 600, 660)]
    out = with_gaps(rows, 1)
    assert [r["time"] for r in out] == [0, 60, 120, 180, 600, 660]
    assert out[3] == {"time": 180}


def test_no_gaps():
    rows = [{"time": t, "open": 1} for t in (0, 300, 600)]
    assert with_gaps(rows, 5) == rows

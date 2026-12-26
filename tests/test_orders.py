import pytest
from helpers import fixture, resolve

from krakenui import orders


def rest_orders():
    closed = fixture("rest_closed_orders.json")["result"]["closed"]
    return {
        txid: orders.from_rest(txid, rec, resolve)
        for txid, rec in closed.items()
    }


def ws_fold(messages, state=None):
    state = dict(state or {})
    for msg in messages:
        for event in msg["data"]:
            oid = event["order_id"]
            state[oid] = orders.merge_ws(state.get(oid), event)
    return state


def test_rest_closed_order():
    o = rest_orders()["OAAAAA-BBBBB-CCCCC1"]
    assert o.pair == "XXBTZUSD"
    assert o.side == "buy"
    assert o.price == 64248.0  # the average, not the limit price
    assert o.price2 is None
    assert o.volume == 0.05 and o.vol_exec == 0.05
    assert o.closetm == 1766703600.5
    assert orders.shows_closed(o)


def test_rest_and_ws_agree():
    rest = rest_orders()["OAAAAA-BBBBB-CCCCC1"]
    state = ws_fold(fixture("ws_executions.json")["fill"])
    ws = orders.from_ws(state["OAAAAA-BBBBB-CCCCC1"], resolve)
    assert ws == rest


def test_ws_partial_fill_still_open():
    msgs = fixture("ws_executions.json")["fill"][:3]
    o = orders.from_ws(ws_fold(msgs)["OAAAAA-BBBBB-CCCCC1"], resolve)
    assert o.status == "open"
    assert o.vol_exec == 0.02
    assert o.price == 64250.1  # open: the limit price
    assert o.closetm is None
    assert orders.shows_open(o)


def test_cancelled_unfilled_left_out():
    o = rest_orders()["OAAAAA-BBBBB-CCCCC2"]
    assert o.status == "canceled"
    assert not orders.shows_closed(o)


def test_partly_filled_cancel_kept_at_average():
    o = rest_orders()["OAAAAA-BBBBB-CCCCC3"]
    assert orders.shows_closed(o)
    assert o.price == 2990.0
    assert o.vol_exec == 0.4


def test_ws_snapshot_prices():
    snap = fixture("ws_executions.json")["snapshot"]
    state = ws_fold([snap])
    limit = orders.from_ws(state["OSNAP1-AAAAA-BBBBB1"], resolve)
    assert limit.price == 50000.0 and limit.price2 is None
    assert limit.opentm == pytest.approx(1798192800.123456)
    stop = orders.from_ws(state["OSNAP1-AAAAA-BBBBB2"], resolve)
    assert stop.price == 2450.0 and stop.price2 == 2400.0
    market = orders.from_ws(state["OSNAP1-AAAAA-BBBBB3"], resolve)
    assert market.price is None
    assert not orders.shows_open(market)


def test_rest_open_stop_matches_ws():
    rec = {
        "status": "open",
        "opentm": 1798196400.0,
        "descr": {
            "pair": "ETHUSD",
            "type": "sell",
            "ordertype": "stop-loss-limit",
            "price": "2450.0",
            "price2": "2400.0",
        },
        "vol": "2.0",
        "vol_exec": "0.0",
        "price": "0.0",
    }
    rest = orders.from_rest("OSNAP1-AAAAA-BBBBB2", rec, resolve)
    state = ws_fold([fixture("ws_executions.json")["snapshot"]])
    ws = orders.from_ws(state["OSNAP1-AAAAA-BBBBB2"], resolve)
    assert rest == ws


def test_relative_trigger_uses_actual_price():
    rec = orders.merge_ws(
        None,
        {
            "order_id": "O1",
            "symbol": "BTC/USD",
            "order_type": "trailing-stop",
            "order_status": "new",
            "triggers": {
                "price": 5.0,
                "price_type": "pct",
                "actual_price": 61000.0,
            },
            "timestamp": "2026-12-25T10:00:00Z",
        },
    )
    assert orders.from_ws(rec, resolve).price == 61000.0


def test_unknown_pair():
    assert orders.from_rest("O", {"descr": {"pair": "NOPE"}}, resolve) is None
    assert orders.from_ws({"symbol": "NO/PE"}, resolve) is None


def test_relative_rest_price_is_none():
    rec = {"status": "open", "descr": {"pair": "XBTUSD", "price": "+5.0%"}}
    assert orders.from_rest("O", rec, resolve).price is None


def test_to_json_has_no_pair():
    o = rest_orders()["OAAAAA-BBBBB-CCCCC1"]
    d = o.to_json()
    assert "pair" not in d
    assert d["id"] == "OAAAAA-BBBBB-CCCCC1"

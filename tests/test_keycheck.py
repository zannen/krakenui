import pytest
import requests
from fakes import FakeClock, FakeKAPI, err, ok

from krakenui.keycheck import KeyChecker, describe
from krakenui.kraken import KrakenClient
from krakenui.store import Store

TOKEN = ok({"token": "secret-token", "expires": 900})
OPEN = ok({"open": {}})
CLOSED = ok({"closed": {}, "count": 0})
DENIED = err("EGeneral:Permission denied")


def make(replies):
    clock = FakeClock()
    kapi = FakeKAPI(replies)
    client = KrakenClient(
        Store(":memory:"), kapi, clock=clock, sleep=clock.sleep
    )
    return KeyChecker(client, clock=clock), kapi, clock


def all_ok():
    return {
        "GetWebSocketsToken": [TOKEN],
        "OpenOrders": [OPEN],
        "ClosedOrders": [CLOSED],
    }


def test_passes():
    checker, _, _ = make(all_ok())
    assert checker.check() == []
    assert checker.problems == []


@pytest.mark.parametrize(
    "method,code",
    [
        ("GetWebSocketsToken", "missing_websocket_permission"),
        ("OpenOrders", "missing_open_orders_permission"),
        ("ClosedOrders", "missing_closed_orders_permission"),
    ],
)
def test_each_missing_permission(method, code):
    replies = all_ok()
    replies[method] = [DENIED]
    checker, _, _ = make(replies)
    assert checker.check() == [code]


def test_several_missing():
    replies = all_ok()
    replies["GetWebSocketsToken"] = [DENIED]
    replies["ClosedOrders"] = [DENIED]
    checker, _, _ = make(replies)
    assert checker.check() == [
        "missing_websocket_permission",
        "missing_closed_orders_permission",
    ]


@pytest.mark.parametrize(
    "error",
    ["EAPI:Invalid key", "EAPI:Invalid signature", "EAPI:Invalid nonce"],
)
def test_invalid_key(error):
    replies = all_ok()
    replies["GetWebSocketsToken"] = [err(error)]
    checker, kapi, _ = make(replies)
    assert checker.check() == ["invalid_key"]
    assert kapi.methods() == ["GetWebSocketsToken"]


def test_unreachable_retried():
    replies = all_ok()
    replies["GetWebSocketsToken"] = [requests.ConnectionError("x"), TOKEN]
    checker, _, clock = make(replies)
    assert checker.check() == ["kraken_unreachable"]
    assert not checker.should_retry()
    clock.now += 30
    assert checker.should_retry()
    assert checker.check() == []
    assert not checker.should_retry()


def test_permission_problem_not_retried():
    replies = all_ok()
    replies["OpenOrders"] = [DENIED]
    checker, _, clock = make(replies)
    checker.check()
    clock.now += 60
    assert not checker.should_retry()


def test_recheck_throttled():
    replies = all_ok()
    replies["OpenOrders"] = [DENIED, OPEN]
    checker, kapi, clock = make(replies)
    checker.check()
    assert checker.recheck() == ["missing_open_orders_permission"]
    assert kapi.methods().count("OpenOrders") == 1
    clock.now += 10
    assert checker.recheck() == []
    assert kapi.methods().count("OpenOrders") == 2


def test_report_adds_problem():
    checker, _, _ = make(all_ok())
    checker.check()
    checker.report(["missing_websocket_permission"])
    assert checker.problems == ["missing_websocket_permission"]


def test_describe_has_no_secrets():
    out = describe(["invalid_key", "missing_websocket_permission"])
    assert out[0]["code"] == "invalid_key"
    assert "WebSocket" in out[1]["message"]

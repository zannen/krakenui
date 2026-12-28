import http.client
import json
import threading

import pytest
import requests
from fakes import FakeKAPI, FakeRunner, err, ok
from helpers import fixture

from krakenui.config import Config
from krakenui.kraken import KrakenClient
from krakenui.private_feed import PrivateFeed, fetch_closed
from krakenui.public_feed import PublicFeed
from krakenui.runtime import App
from krakenui.server import make_server
from krakenui.store import Store

SECRET = "c3VwZXJzZWNyZXQ="
TOKEN = "ws-token-value"
T0 = 1766700000
STATIC = {"/": ("text/html; charset=utf-8", b"<!doctype html>")}


def kapi_replies(token=None):
    return {
        "AssetPairs": [fixture("rest_asset_pairs.json")],
        "GetWebSocketsToken": [token or ok({"token": TOKEN, "expires": 900})],
        "OpenOrders": [ok({"open": {}})],
        "ClosedOrders": [fixture("rest_closed_orders.json")],
        "OHLC": [fixture("rest_ohlc.json")],
    }


class Env:
    def __init__(self, replies):
        self.kapi = FakeKAPI(replies)
        self.store = Store(":memory:")
        cfg = Config(key="key", secret=SECRET, port=0, max_candles=100)
        client = KrakenClient(self.store, self.kapi, cache_seconds=0)
        self.runners = {"public": FakeRunner(), "private": FakeRunner()}
        self.app = App(
            cfg,
            self.store,
            client,
            public=lambda app: PublicFeed(
                app.client,
                app.store,
                app.hub,
                app.sync,
                lambda s: app.set_feed("public", s),
                runner=self.runners["public"],
            ),
            private=lambda app: PrivateFeed(
                app.client,
                app.store,
                app.hub,
                lambda s: app.set_feed("private", s),
                app.on_fatal,
                runner=self.runners["private"],
            ),
            wall=lambda: T0 + 7200,
        )
        self.app.backfill.start = lambda: None
        self.app._load_pairs()  # pylint: disable=protected-access
        self.app.checker.check()
        if not self.app.problems:
            self.app.start_feeds()
        self.httpd = make_server(self.app, STATIC, "127.0.0.1", 0)
        self.port = self.httpd.server_address[1]
        threading.Thread(
            target=self.httpd.serve_forever, args=(0.05,), daemon=True
        ).start()
        self.responses = []

    def get(self, path, host=None):
        r = requests.get(
            f"http://127.0.0.1:{self.port}{path}",
            headers={"Host": host or f"127.0.0.1:{self.port}"},
            timeout=5,
        )
        self.responses.append(r.text)
        return r

    def close(self):
        self.app.stopping.set()
        self.httpd.shutdown()
        self.httpd.server_close()
        self.store.close()


@pytest.fixture(name="env")
def fixture_env():
    e = Env(kapi_replies())
    yield e
    for text in e.responses:
        assert SECRET not in text and TOKEN not in text
    e.close()


@pytest.fixture(name="bad_env")
def fixture_bad_env():
    e = Env(kapi_replies(err("EGeneral:Permission denied")))
    yield e
    e.close()


def test_security_headers(env):
    r = env.get("/")
    assert r.status_code == 200
    assert r.headers["Content-Security-Policy"].startswith("default-src")
    assert "frame-ancestors 'none'" in r.headers["Content-Security-Policy"]
    assert r.headers["X-Content-Type-Options"] == "nosniff"
    assert r.headers["Referrer-Policy"] == "no-referrer"


@pytest.mark.parametrize(
    "host", ["evil.example:80", "127.0.0.1:1", "localhost"]
)
def test_bad_host_rejected(env, host):
    assert env.get("/api/status", host=host).status_code == 403


def test_localhost_host_allowed(env):
    r = env.get("/api/status", host=f"localhost:{env.port}")
    assert r.status_code == 200


def test_status_ok(env):
    body = env.get("/api/status").json()
    assert body["ok"] is True and body["problems"] == []
    assert set(body["feeds"]) == {"public", "private"}


def test_config(env):
    body = env.get("/api/config").json()
    assert body["default_pair"] == "XBTUSD"
    assert body["intervals"][-1] == 21600


def test_pairs_with_orders_first(env):
    env.app.private.on_message(
        env.runners["private"], fixture("ws_executions.json")["snapshot"]
    )
    pairs = env.get("/api/pairs").json()
    names = [p["altname"] for p in pairs]
    assert names[:2] == ["ETHUSD", "XBTUSD"]  # both have open orders
    assert pairs[0]["has_orders"] and not pairs[-1]["has_orders"]
    assert pairs[0]["pair_decimals"] == 2
    assert pairs[1]["symbol"] == "BTC/USD"


def test_candles_include_forming(env):
    body = env.get("/api/candles?pair=XBTUSD&interval=1").json()
    times = [c["time"] for c in body["candles"]]
    assert times == [T0, T0 + 60, T0 + 120]
    assert body["candles"][0] == {
        "time": T0,
        "open": 64000.0,
        "high": 64100.0,
        "low": 63900.0,
        "close": 64050.0,
        "volume": 1.5,
    }
    assert body["more_before"] is False


def test_candles_gap_and_scroll_back(env):
    older = [(T0 - 600 + 60 * i, 1, 2, 0.5, 1, 1, 1, 1) for i in range(3)]
    env.store.upsert_candles("XXBTZUSD", 1, older, "rest")
    body = env.get("/api/candles?pair=XBTUSD&interval=1").json()
    times = [c["time"] for c in body["candles"]]
    # a whitespace item after the older run marks the gap
    assert times == [
        T0 - 600,
        T0 - 540,
        T0 - 480,
        T0 - 420,
        T0,
        T0 + 60,
        T0 + 120,
    ]
    assert body["candles"][3] == {"time": T0 - 420}
    body = env.get(f"/api/candles?pair=XBTUSD&interval=1&before={T0}")
    body = body.json()
    times = [c["time"] for c in body["candles"]]
    assert times == [T0 - 600, T0 - 540, T0 - 480, T0 - 420]
    assert body["more_before"] is False
    body = env.get(f"/api/candles?pair=XBTUSD&interval=1&after={T0 + 60}")
    assert [c["time"] for c in body.json()["candles"]] == [T0 + 60, T0 + 120]


def test_candles_bad_requests(env):
    assert env.get("/api/candles?pair=NOPE&interval=1").status_code == 400
    assert env.get("/api/candles?pair=XBTUSD&interval=7").status_code == 400
    assert env.get("/api/candles?pair=XBTUSD").status_code == 400
    r = env.get("/api/candles?pair=XBTUSD&interval=1&before=x")
    assert r.status_code == 400
    assert env.get("/api/nope").status_code == 404


def test_candles_502_when_kraken_fails_and_nothing_stored(env):
    env.kapi.replies["OHLC"] = [err("EService:Unavailable")]
    r = env.get("/api/candles?pair=ETHUSD&interval=5")
    assert r.status_code == 502
    # with stored candles, those are served
    env.store.upsert_candles(
        "XETHZUSD", 5, [(T0, 1, 2, 0.5, 1, 1, 1, 1)], "rest"
    )
    r = env.get("/api/candles?pair=ETHUSD&interval=5")
    assert r.status_code == 200 and len(r.json()["candles"]) == 1


def test_orders(env):
    env.app.private.catch_up = lambda: None
    fetch_closed(env.app.client, env.store, None)
    body = env.get(f"/api/orders?pair=XBTUSD&since={T0}").json()
    assert [o["id"] for o in body["closed"]] == ["OAAAAA-BBBBB-CCCCC1"]
    assert body["open"] == [] and body["backfilling"] is False
    body = env.get(f"/api/orders?pair=XBTUSD&since={T0}&until={T0}").json()
    assert body["closed"] == []
    assert env.get("/api/orders?pair=XBTUSD").status_code == 400


def read_events(resp, n):
    """The first n SSE events of a streaming response."""
    events, event, data = [], None, None
    while len(events) < n:
        line = resp.fp.readline().decode().rstrip("\n")
        if line.startswith("event: "):
            event = line[7:]
        elif line.startswith("data: "):
            data = json.loads(line[6:])
        elif line == "" and event:
            events.append((event, data))
            event = None
    return events


def test_stream(env):
    conn = http.client.HTTPConnection("127.0.0.1", env.port, timeout=5)
    conn.request(
        "GET",
        "/api/stream?pair=XBTUSD&interval=1",
        headers={"Host": f"127.0.0.1:{env.port}"},
    )
    resp = conn.getresponse()
    assert resp.status == 200
    assert resp.getheader("Content-Type") == "text/event-stream"
    first = read_events(resp, 2)
    assert [e for e, _ in first] == ["status", "orders"]
    assert first[1][1] == {"open": [], "closed": []}
    # connecting counts as a viewer, which subscribes to ohlc
    sub = env.runners["public"].sent[-1]
    assert sub["params"]["channel"] == "ohlc"
    env.app.hub.publish_candle("XXBTZUSD", 1, {"time": T0})
    assert read_events(resp, 1) == [("candle", {"time": T0})]
    conn.close()


def test_stream_pings_when_idle(env, monkeypatch):
    monkeypatch.setattr("krakenui.server.PING_SECONDS", 0.1)
    conn = http.client.HTTPConnection("127.0.0.1", env.port, timeout=5)
    conn.request(
        "GET",
        "/api/stream?pair=XBTUSD&interval=1",
        headers={"Host": f"127.0.0.1:{env.port}"},
    )
    resp = conn.getresponse()
    events = read_events(resp, 3)
    assert events[2] == ("ping", {})
    conn.close()


def test_candles_say_whether_synced(env):
    body = env.get("/api/candles?pair=XBTUSD&interval=1").json()
    assert body["synced"] is True
    env.kapi.replies["OHLC"] = [err("EAPI:Rate limit exceeded")]
    env.app.client.cache.clear()
    body = env.get("/api/candles?pair=XBTUSD&interval=1").json()
    # stored candles are still served, marked as possibly incomplete
    assert body["synced"] is False and len(body["candles"]) == 3


def test_key_problem_503(bad_env):
    for path in (
        "/api/candles?pair=XBTUSD&interval=1",
        "/api/orders?pair=XBTUSD&since=0",
        "/api/stream?pair=XBTUSD&interval=1",
    ):
        r = bad_env.get(path)
        assert r.status_code == 503
        codes = [p["code"] for p in r.json()["problems"]]
        assert codes == ["missing_websocket_permission"]
    body = bad_env.get("/api/status").json()
    assert body["ok"] is False
    # pairs and config still answer
    assert bad_env.get("/api/config").status_code == 200
    assert not bad_env.app.started


def test_recheck_starts_feeds(bad_env):
    bad_env.kapi.replies["GetWebSocketsToken"] = [ok({"token": TOKEN})]
    body = bad_env.get("/api/status?recheck=1").json()
    # throttled: the startup check was under 10s ago
    assert body["ok"] is False
    bad_env.app.checker.checked_at -= 10
    body = bad_env.get("/api/status?recheck=1").json()
    assert body["ok"] is True
    assert bad_env.app.started
    r = bad_env.get("/api/candles?pair=XBTUSD&interval=1")
    assert r.status_code == 200


def test_ws_permission_lost_raises_problem(env):
    env.app.on_fatal(["missing_websocket_permission"])
    r = env.get("/api/orders?pair=XBTUSD&since=0")
    assert r.status_code == 503

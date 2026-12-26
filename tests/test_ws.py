import json

import websocket
from fakes import FakeClock

from krakenui.ws import Backoff, FatalError, WSRunner


class FakeWS:
    """recv() plays a script: a dict (sent as JSON), None (a 1s timeout)
    or an exception. Each recv advances the clock by a second. When the
    script runs out, every recv times out."""

    def __init__(self, clock, script):
        self.clock = clock
        self.script = list(script)
        self.sent = []
        self.closed = False

    def settimeout(self, _):
        pass

    def recv(self):
        self.clock.now += 1
        item = self.script.pop(0) if self.script else None
        if item is None:
            raise websocket.WebSocketTimeoutException("timeout")
        if isinstance(item, BaseException):
            raise item
        return json.dumps(item)

    def send(self, text):
        self.sent.append(json.loads(text))

    def close(self):
        self.closed = True


class Recorder:
    def __init__(self):
        self.opens = []
        self.messages = []

    def on_open(self, runner, reconnect):
        del runner
        self.opens.append(reconnect)

    def on_message(self, runner, msg):
        self.messages.append(msg)
        del runner
        if msg.get("fatal"):
            raise FatalError(["missing_websocket_permission"])


def make(scripts, handler=None, connect_errors=0):
    clock = FakeClock()
    statuses, fatals, sockets = [], [], []
    handler = handler or Recorder()
    failures = [connect_errors]

    def connect(url, timeout):
        del url, timeout
        if failures[0]:
            failures[0] -= 1
            raise OSError("refused")
        if not scripts:
            runner.stop()
            raise OSError("no more")
        ws = FakeWS(clock, scripts.pop(0))
        sockets.append(ws)
        return ws

    runner = WSRunner(
        "test",
        "wss://example.invalid",
        handler,
        statuses.append,
        fatals.append,
        connect=connect,
        clock=clock,
        rand=lambda: 1.0,
    )
    waits = []

    def wait(seconds):
        waits.append(seconds)
        clock.now += seconds

    runner.wait = wait
    return runner, handler, statuses, fatals, sockets, waits, clock


def test_backoff_doubles_to_cap_with_jitter():
    b = Backoff(rand=lambda: 1.0)
    assert [b.next() for _ in range(8)] == [1, 2, 4, 8, 16, 32, 60, 60]
    b.reset()
    assert b.next() == 1
    half = Backoff(rand=lambda: 0.0)
    assert half.next() == 0.5


def test_heartbeat_timeout_forces_reconnect():
    msg = {"channel": "heartbeat"}
    runner, handler, statuses, _, sockets, waits, _ = make(
        [[msg, msg], [msg]]
    )
    runner.run()
    # two connections; the second was a reconnect
    assert handler.opens == [False, True]
    assert sockets[0].closed
    assert statuses[:3] == ["connecting", "live", "reconnecting"]
    assert waits[0] == 1


def test_ping_every_15s():
    runner, _, _, _, sockets, _, _ = make([[]])
    runner.run()
    pings = [m for m in sockets[0].sent if m == {"method": "ping"}]
    assert len(pings) == 2  # at 15s and 30s, lost after 31s


def test_messages_delivered():
    runner, handler, _, _, _, _, _ = make([[{"a": 1}, {"b": 2}]])
    runner.run()
    assert handler.messages == [{"a": 1}, {"b": 2}]


def test_connect_failures_back_off():
    runner, handler, _, _, _, waits, _ = make([[]], connect_errors=3)
    runner.run()
    assert waits[:3] == [1, 2, 4]
    assert handler.opens == [False]


def test_backoff_resets_after_5_minutes_connected():
    long_ = [{"channel": "heartbeat"}] * 310
    runner, _, _, _, _, waits, _ = make([[], [], long_, []])
    runner.run()
    # 1, 2 after the short ones, then reset to 1 after the long one
    assert waits[:3] == [1, 2, 1]


def test_fatal_stops_without_reconnect():
    runner, _, statuses, fatals, sockets, _, _ = make(
        [[{"fatal": True}], []]
    )
    runner.run()
    assert fatals == [["missing_websocket_permission"]]
    assert statuses[-1] == "error"
    assert len(sockets) == 1


def test_connection_error_reconnects():
    closed = websocket.WebSocketConnectionClosedException("closed")
    runner, handler, _, _, _, _, _ = make([[{"a": 1}, closed], []])
    runner.run()
    assert handler.opens == [False, True]


def test_send_when_not_connected():
    runner, _, _, _, _, _, _ = make([])
    assert runner.send({"x": 1}) is False

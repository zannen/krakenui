"""Fakes for Kraken's REST API (KAPI) and the clock."""

import copy


class FakeClock:
    def __init__(self, now=1000.0):
        self.now = now
        self.slept = []

    def __call__(self):
        return self.now

    def sleep(self, seconds):
        self.slept.append(seconds)
        self.now += seconds


class FakeKAPI:
    """Replies are queued per method: a dict reply, or an exception to
    raise. The last reply for a method is repeated."""

    def __init__(self, replies=None):
        self.replies = {k: list(v) for k, v in (replies or {}).items()}
        self.calls = []

    def add(self, method, *replies):
        self.replies.setdefault(method, []).extend(replies)

    def _reply(self, method, data):
        self.calls.append((method, copy.deepcopy(data)))
        queue = self.replies.get(method)
        if not queue:
            raise AssertionError(f"unexpected call {method}")
        reply = queue.pop(0) if len(queue) > 1 else queue[0]
        if isinstance(reply, BaseException):
            raise reply
        return copy.deepcopy(reply)

    def query_public(self, method, data=None, timeout=None):
        del timeout
        return self._reply(method, data)

    def query_private(self, method, data=None, timeout=None):
        del timeout
        return self._reply(method, data)

    def methods(self):
        return [m for m, _ in self.calls]


def ok(result):
    return {"error": [], "result": result}


def err(*errors):
    return {"error": list(errors)}


class FakeRunner:
    """Stands in for WSRunner: records what is sent."""

    def __init__(self):
        self.sent = []
        self.connected = True

    def send(self, obj):
        if self.connected:
            self.sent.append(obj)
        return self.connected

    def start(self):
        pass

    def stop(self):
        pass

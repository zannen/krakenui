"""The WebSocket runner shared by both feeds: connect, heartbeat, and
reconnect with back-off."""

import json
import logging
import random
import threading
import time
from typing import Any, Callable, Protocol

import websocket

from .errors import APIError, UnreachableError

log = logging.getLogger("krakenui.ws")

PING_SECONDS = 15
LOST_SECONDS = 30
BACKOFF_FIRST = 1.0
BACKOFF_MAX = 60.0
BACKOFF_RESET_SECONDS = 300
CONNECT_TIMEOUT = 10


class FatalError(Exception):
    """Stop the feed and don't reconnect, e.g. the key lacks a permission.
    problems holds the problem codes."""

    def __init__(self, problems: list[str], message: str = ""):
        super().__init__(message or ", ".join(problems))
        self.problems = problems


class Handler(Protocol):
    """What a feed provides to its runner."""

    def on_open(self, runner: "WSRunner", reconnect: bool) -> None: ...

    def on_message(self, runner: "WSRunner", msg: dict) -> None: ...


class Backoff:
    """Doubling delays from 1s to 60s, each scaled by a random 50-100%."""

    def __init__(self, rand: Callable[[], float] = random.random):
        self.rand = rand
        self.current = BACKOFF_FIRST

    def next(self) -> float:
        delay = self.current * (0.5 + self.rand() / 2)
        self.current = min(BACKOFF_MAX, self.current * 2)
        return delay

    def reset(self) -> None:
        self.current = BACKOFF_FIRST


class WSRunner:  # pylint: disable=too-many-instance-attributes
    """Runs one WebSocket connection in its own thread, reconnecting when it
    is lost. A connection counts as lost when nothing (data or heartbeat)
    arrives for 30s; a ping is sent every 15s."""

    def __init__(  # pylint: disable=too-many-arguments
        self,
        name: str,
        url: str,
        handler: Handler,
        on_status: Callable[[str], None],
        on_fatal: Callable[[list[str]], None],
        connect: Callable[..., Any] = websocket.create_connection,
        clock: Callable[[], float] = time.monotonic,
        rand: Callable[[], float] = random.random,
    ):
        self.name = name
        self.url = url
        self.handler = handler
        self.on_status = on_status
        self.on_fatal = on_fatal
        self.connect = connect
        self.clock = clock
        self.backoff = Backoff(rand)
        self.stopped = threading.Event()
        self.ws: Any = None
        self.send_lock = threading.Lock()
        self.thread: threading.Thread | None = None
        self.state = "stopped"
        # each start() is a new generation; older threads see they're stale
        self.generation = 0

    def _status(self, state: str) -> None:
        if state != self.state:
            self.state = state
            self.on_status(state)

    def start(self) -> None:
        self.generation += 1
        self.stopped.clear()
        self.thread = threading.Thread(
            target=self.run, name=self.name, daemon=True
        )
        self.thread.start()

    def stop(self) -> None:
        self.stopped.set()
        ws = self.ws
        if ws is not None:
            try:
                ws.close()
            except (websocket.WebSocketException, OSError):
                pass

    def send(self, obj: dict) -> bool:
        """Send a message if connected; False if not."""
        ws = self.ws
        if ws is None:
            return False
        try:
            with self.send_lock:
                ws.send(json.dumps(obj))
            return True
        except (websocket.WebSocketException, OSError) as e:
            log.info("%s: send failed: %s", self.name, e)
            return False

    def wait(self, seconds: float) -> None:
        self.stopped.wait(seconds)

    def halted(self, generation: int) -> bool:
        return self.stopped.is_set() or generation != self.generation

    def run(self) -> None:
        generation = self.generation
        connected_before = False
        while not self.halted(generation):
            self._status("reconnecting" if connected_before else "connecting")
            outcome = self.run_once(connected_before, generation)
            if outcome == "fatal" or self.halted(generation):
                break
            connected_before = connected_before or outcome == "lost"
            self._status("reconnecting")
            self.wait(self.backoff.next())

    def run_once(self, reconnect: bool, generation: int = 0) -> str:
        """One connection, from connect to loss. Returns "failed" (no
        connection made), "lost", "fatal" or "stopped"."""
        try:
            ws = self.connect(self.url, timeout=CONNECT_TIMEOUT)
        except (websocket.WebSocketException, OSError) as e:
            log.warning("%s: cannot connect: %s", self.name, e)
            return "failed"
        self.ws = ws
        connected_at = self.clock()
        try:
            self.handler.on_open(self, reconnect)
            self._status("live")
            log.info("%s: connected", self.name)
            self._pump(ws, generation)
            outcome = "stopped" if self.halted(generation) else "lost"
        except FatalError as e:
            log.error("%s: stopping: %s", self.name, e)
            self._status("error")
            self.on_fatal(e.problems)
            outcome = "fatal"
        except (
            websocket.WebSocketException,
            OSError,
            ValueError,
            APIError,
            UnreachableError,
        ) as e:
            log.warning("%s: connection lost: %s", self.name, e)
            outcome = "lost"
        finally:
            self.ws = None
            try:
                ws.close()
            except (websocket.WebSocketException, OSError):
                pass
        if self.clock() - connected_at >= BACKOFF_RESET_SECONDS:
            self.backoff.reset()
        return outcome

    def _pump(self, ws: Any, generation: int) -> None:
        ws.settimeout(1)
        last_rx = last_ping = self.clock()
        while not self.halted(generation):
            try:
                text = ws.recv()
            except websocket.WebSocketTimeoutException:
                text = None
            now = self.clock()
            if text:
                last_rx = now
                msg = json.loads(text)
                if isinstance(msg, dict):
                    self.handler.on_message(self, msg)
            if now - last_ping >= PING_SECONDS:
                self.send({"method": "ping"})
                last_ping = now
            if now - last_rx > LOST_SECONDS:
                log.warning("%s: nothing for %ds", self.name, LOST_SECONDS)
                return

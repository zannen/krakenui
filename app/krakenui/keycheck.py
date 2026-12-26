"""Checking that the API key has the permissions the app needs."""

import logging
import threading
import time
from typing import Callable

from .errors import APIError, KeyPermissionError, UnreachableError
from .kraken import KrakenClient

log = logging.getLogger("krakenui.keycheck")

PERMISSION_DENIED = "EGeneral:Permission denied"
INVALID_KEY_ERRORS = (
    "EAPI:Invalid key",
    "EAPI:Invalid signature",
    "EAPI:Invalid nonce",
)
# problem code -> message, for the log and the API
PROBLEMS = {
    "missing_websocket_permission": (
        "This key doesn't have WebSocket permission (Access WebSocket API)."
    ),
    "missing_open_orders_permission": (
        "This key can't query open orders (Query open orders & trades)."
    ),
    "missing_closed_orders_permission": (
        "This key can't query closed orders (Query closed orders & trades)."
    ),
    "invalid_key": "Kraken doesn't accept this API key or secret.",
    "kraken_unreachable": "Kraken can't be reached; retrying.",
    "kraken_error": "Kraken returned an error; retrying.",
}
# problems that go away by themselves, so the check is retried
RETRY_PROBLEMS = ("kraken_unreachable", "kraken_error")
RETRY_SECONDS = 30
RECHECK_SECONDS = 10


def problem_for(error: Exception, permission_problem: str) -> str:
    """The problem code for an error from a call that needs the permission
    behind permission_problem."""
    if isinstance(error, KeyPermissionError):
        return error.problems[0]
    if isinstance(error, UnreachableError):
        return "kraken_unreachable"
    if isinstance(error, APIError):
        if PERMISSION_DENIED in error.errors:
            return permission_problem
        if any(e in INVALID_KEY_ERRORS for e in error.errors):
            return "invalid_key"
    return "kraken_error"


def describe(codes: list[str]) -> list[dict]:
    return [{"code": c, "message": PROBLEMS.get(c, c)} for c in codes]


class KeyChecker:
    """Runs the check at startup and on request (at most every 10s), and
    holds the current problems. problems is None until the first check."""

    def __init__(
        self,
        client: KrakenClient,
        clock: Callable[[], float] = time.monotonic,
    ):
        self.client = client
        self.clock = clock
        self.lock = threading.Lock()
        self.problems: list[str] | None = None
        self.checked_at: float | None = None

    def _calls(self) -> list[tuple[Callable[[], object], str]]:
        return [
            (self.client.ws_token, "missing_websocket_permission"),
            (self.client.open_orders, "missing_open_orders_permission"),
            (self.client.closed_orders, "missing_closed_orders_permission"),
        ]

    def check(self) -> list[str]:
        """Make the three calls and return the problems found."""
        with self.lock:
            problems: list[str] = []
            for call, permission_problem in self._calls():
                try:
                    call()
                except (APIError, UnreachableError) as e:
                    code = problem_for(e, permission_problem)
                    log.warning("API key check: %s (%s)", code, e)
                    if code not in problems:
                        problems.append(code)
                    if code in ("invalid_key", "kraken_unreachable"):
                        break  # the other calls would fail the same way
            self.problems = problems
            self.checked_at = self.clock()
            if not problems:
                log.info("API key check passed")
            return problems

    def recheck(self) -> list[str]:
        """Check again, unless the last check was under 10s ago."""
        with self.lock:
            recent = (
                self.checked_at is not None
                and self.clock() - self.checked_at < RECHECK_SECONDS
                and self.problems is not None
            )
            if recent:
                return list(self.problems or [])
        return self.check()

    def report(self, codes: list[str]) -> None:
        """Problems found elsewhere, e.g. a WebSocket permission error."""
        with self.lock:
            for code in codes:
                log.warning("API key problem: %s", code)
            self.problems = list(dict.fromkeys((self.problems or []) + codes))

    def should_retry(self) -> bool:
        with self.lock:
            return (
                bool(self.problems)
                and all(p in RETRY_PROBLEMS for p in self.problems or [])
                and self.checked_at is not None
                and self.clock() - self.checked_at >= RETRY_SECONDS
            )

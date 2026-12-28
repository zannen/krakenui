"""PrivateFeed: your orders, live from the WebSocket executions channel."""

import logging
import threading
import time
from typing import Callable

from .errors import APIError, RateLimitedError, UnreachableError
from .hub import Hub
from .keycheck import problem_for
from .kraken import KrakenClient
from .orders import (
    CLOSED_STATUSES,
    WS_STATUS,
    Order,
    from_rest,
    from_ws,
    merge_ws,
    shows_closed,
    shows_open,
)
from .store import Store
from .ws import FatalError, WSRunner

log = logging.getLogger("krakenui.private")

URL = "wss://ws-auth.kraken.com/v2"
BATCH_DELAY = 5
BATCH_MAX = 50
CATCH_UP_OVERLAP = 300
CATCH_UP_RETRY_SECONDS = 30
KEY_PROBLEMS = ("missing_websocket_permission", "invalid_key")


def fetch_closed(
    client: KrakenClient, store: Store, start: float | None, ofs: int = 0
) -> tuple[list[Order], int, int]:
    """One page of REST ClosedOrders saved to the store. Returns the
    orders, how many were on the page and Kraken's total count."""
    page, count = client.closed_orders(ofs=ofs, start=start)
    items = []
    for txid, rec in page.items():
        order = from_rest(txid, rec, client.resolve)
        if order is not None:
            items.append((order, rec))
    store.upsert_orders(items, "rest")
    return [o for o, _ in items], len(page), count


class PrivateFeed:  # pylint: disable=too-many-instance-attributes
    """One connection to Kraken's private WebSocket (executions): holds
    the open orders of every pair, and saves orders as they finish."""

    def __init__(  # pylint: disable=too-many-arguments
        self,
        client: KrakenClient,
        store: Store,
        hub: Hub,
        on_status: Callable[[str], None],
        on_fatal: Callable[[list[str]], None],
        clock: Callable[[], float] = time.monotonic,
        runner: WSRunner | None = None,
    ):
        self.client = client
        self.store = store
        self.hub = hub
        self.clock = clock
        self.lock = threading.Lock()
        self.raw: dict[str, dict] = {}  # txid -> merged executions events
        self.open: dict[str, Order] = {}
        self.pending: list[str] = []  # finished txids for QueryOrders
        self.pending_since: float | None = None
        self.runner = runner or WSRunner(
            "private", URL, self, on_status, on_fatal
        )
        self.stopped = threading.Event()
        self.wait: Callable[[float], bool] = self.stopped.wait
        self.catch_up_generation = 0

    def start(self) -> None:
        self.stopped.clear()
        self.runner.start()

    def stop(self) -> None:
        self.stopped.set()
        self.runner.stop()

    # open orders

    def open_for(self, pair: str) -> list[dict]:
        with self.lock:
            orders = [
                o
                for o in self.open.values()
                if o.pair == pair and shows_open(o)
            ]
        return [o.to_json() for o in sorted(orders, key=lambda o: o.id)]

    def open_pairs(self) -> set[str]:
        with self.lock:
            return {o.pair for o in self.open.values() if shows_open(o)}

    def _publish(self, pairs: set[str], closed: list[Order]) -> None:
        if pairs:
            self.hub.publish_orders(
                pairs, self.open_for, [o for o in closed if shows_closed(o)]
            )

    # WebSocket

    def on_open(self, runner: WSRunner, reconnect: bool) -> None:
        del reconnect
        try:
            token = self.client.ws_token()
        except APIError as e:
            code = problem_for(e, "missing_websocket_permission")
            if code in KEY_PROBLEMS:
                raise FatalError([code], str(e)) from e
            raise
        runner.send(
            {
                "method": "subscribe",
                "params": {
                    "channel": "executions",
                    "token": token,
                    "snap_orders": True,
                    "snap_trades": False,
                },
            }
        )
        with self.lock:
            self.catch_up_generation += 1
        threading.Thread(target=self.catch_up, daemon=True).start()

    def on_message(self, runner: WSRunner, msg: dict) -> None:
        del runner
        if msg.get("method") == "subscribe" and not msg.get("success", True):
            error = str(msg.get("error", ""))
            log.warning("executions subscribe failed: %s", error)
            if "Permission denied" in error:
                raise FatalError(["missing_websocket_permission"], error)
            if "Invalid" in error or "token" in error.lower():
                raise ValueError(error)  # reconnect with a new token
            return
        if msg.get("channel") != "executions":
            return
        items = [d for d in msg.get("data", []) if d.get("order_id")]
        if msg.get("type") == "snapshot":
            self._snapshot(items)
        else:
            self._update(items)

    def _snapshot(self, items: list[dict]) -> None:
        with self.lock:
            pairs = {o.pair for o in self.open.values()}
            self.raw, self.open = {}, {}
            for d in items:
                merged = merge_ws(None, d)
                order = from_ws(merged, self.client.resolve)
                self.raw[d["order_id"]] = merged
                if order is not None:
                    self.open[order.id] = order
                    pairs.add(order.pair)
        self._publish(pairs, [])
        if items:
            threading.Thread(target=self.fill_open_times, daemon=True).start()

    def fill_open_times(self) -> None:
        """Set the snapshot's orders' creation times from REST OpenOrders
        (one call per connection): the snapshot's timestamps may not be
        when the orders were created."""
        try:
            recs = self.client.open_orders()
        except (APIError, UnreachableError) as e:
            log.warning("OpenOrders for creation times: %s", e)
            return
        pairs: set[str] = set()
        with self.lock:
            for txid, rec in recs.items():
                merged = self.raw.get(txid)
                if merged is None or rec.get("opentm") is None:
                    continue  # finished since, or no time given
                merged["_opentm_rest"] = float(rec["opentm"])
                order = from_ws(merged, self.client.resolve)
                if order is not None:
                    self.open[txid] = order
                    pairs.add(order.pair)
        self._publish(pairs, [])

    def _update(self, items: list[dict]) -> None:
        closed: list[tuple[Order, dict]] = []
        pairs: set[str] = set()
        with self.lock:
            for d in items:
                oid = d["order_id"]
                merged = merge_ws(self.raw.get(oid), d)
                order = from_ws(merged, self.client.resolve)
                old = self.open.pop(oid, None)
                if old is not None:
                    pairs.add(old.pair)
                status = WS_STATUS.get(merged.get("order_status", ""), "")
                if status in CLOSED_STATUSES:
                    self.raw.pop(oid, None)
                    self._queue(oid)
                    if order is not None:
                        closed.append((order, merged))
                        pairs.add(order.pair)
                else:
                    self.raw[oid] = merged
                    if order is not None:
                        self.open[oid] = order
                        pairs.add(order.pair)
        self.store.upsert_orders(closed, "ws")
        self._publish(pairs, [o for o, _ in closed])

    # QueryOrders batch

    def _queue(self, txid: str) -> None:
        """The caller holds the lock."""
        if txid not in self.pending:
            self.pending.append(txid)
        if self.pending_since is None:
            self.pending_since = self.clock()

    def tick(self) -> None:
        """Called every second or so: send the QueryOrders batch 5s after
        its first txid, or once 50 are waiting."""
        with self.lock:
            due = bool(self.pending) and (
                len(self.pending) >= BATCH_MAX
                or self.clock() - (self.pending_since or 0) >= BATCH_DELAY
            )
        if due:
            self.flush()

    def flush(self) -> None:
        with self.lock:
            batch = self.pending[:BATCH_MAX]
        try:
            result = self.client.query_orders(batch)
        except (APIError, UnreachableError) as e:
            log.warning("QueryOrders: %s", e)
            with self.lock:
                self.pending_since = self.clock()  # try again later
            return
        items = []
        for txid, rec in result.items():
            order = from_rest(txid, rec, self.client.resolve)
            if order is not None:
                items.append((order, rec))
        self.store.upsert_orders(items, "rest")
        with self.lock:
            self.pending = [t for t in self.pending if t not in batch]
            self.pending_since = self.clock() if self.pending else None
        self._publish({o.pair for o, _ in items}, [o for o, _ in items])

    # REST catch-up

    def catch_up(self) -> None:
        """Closed orders that finished while the feed was down (or the app
        wasn't running), from the newest stored closetm minus 5 minutes.
        With nothing stored, the backfill fetches everything. Retries
        (e.g. when rate limited) until done, the feed stops, or a newer
        connection starts its own catch-up."""
        with self.lock:
            generation = self.catch_up_generation
        newest = self.store.newest_closetm()
        if newest is None:
            return
        found: list[Order] = []
        ofs = 0
        while True:
            try:
                orders, n, count = fetch_closed(
                    self.client, self.store, newest - CATCH_UP_OVERLAP, ofs
                )
            except (APIError, UnreachableError) as e:
                log.warning("closed orders catch-up: %s; retrying", e)
                delay = (
                    e.retry_in
                    if isinstance(e, RateLimitedError)
                    else CATCH_UP_RETRY_SECONDS
                )
                if self.wait(delay):
                    return  # stopped
                with self.lock:
                    if generation != self.catch_up_generation:
                        return  # superseded by a newer connection's
                continue
            found += orders
            ofs += n
            if n == 0 or ofs >= count:
                break
        if found:
            log.info("caught up %d closed orders", len(found))
        self._publish({o.pair for o in found}, found)

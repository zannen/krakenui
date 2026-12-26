"""The one-time background fetch of your whole closed-order history."""

import logging
import threading
from typing import Callable

from .errors import APIError, RateLimitedError, UnreachableError
from .kraken import KrakenClient
from .orders import Order
from .private_feed import fetch_closed
from .store import Store

log = logging.getLogger("krakenui.backfill")

STATE_KEY = "closed_orders_backfill"
RETRY_SECONDS = 30


class Backfill:
    """Fetches ClosedOrders page by page (newest first), saving the offset
    so that an interrupted backfill carries on after a restart. The
    client's call pacing keeps it within Kraken's rate limit."""

    def __init__(  # pylint: disable=too-many-arguments
        self,
        client: KrakenClient,
        store: Store,
        on_running: Callable[[bool], None],
        on_orders: Callable[[list[Order]], None],
        wait: Callable[[float], bool] | None = None,
    ):
        self.client = client
        self.store = store
        self.on_running = on_running
        self.on_orders = on_orders
        self.stopped = threading.Event()
        self.wait = wait or self.stopped.wait
        self.thread: threading.Thread | None = None
        self.generation = 0

    @property
    def done(self) -> bool:
        return bool(self.store.get_state(STATE_KEY, {}).get("done"))

    def start(self) -> None:
        if self.done:
            return
        self.generation += 1
        self.stopped.clear()
        self.thread = threading.Thread(
            target=self.run, name="backfill", daemon=True
        )
        self.thread.start()

    def stop(self) -> None:
        self.stopped.set()

    def run(self) -> None:
        state = self.store.get_state(STATE_KEY, {"ofs": 0, "done": False})
        if state.get("done"):
            return
        generation = self.generation
        self.on_running(True)
        ofs = int(state.get("ofs", 0))
        log.info("backfilling closed orders from offset %d", ofs)
        try:
            while not self.stopped.is_set() and generation == self.generation:
                try:
                    orders, n, count = fetch_closed(
                        self.client, self.store, None, ofs
                    )
                except RateLimitedError as e:
                    self.wait(e.retry_in)
                    continue
                except (APIError, UnreachableError) as e:
                    log.warning("backfill: %s", e)
                    self.wait(RETRY_SECONDS)
                    continue
                ofs += n
                done = n == 0 or ofs >= count
                self.store.set_state(STATE_KEY, {"ofs": ofs, "done": done})
                if orders:
                    self.on_orders(orders)
                if done:
                    log.info("backfill done: %d closed orders", ofs)
                    break
        finally:
            if generation == self.generation:
                self.on_running(False)

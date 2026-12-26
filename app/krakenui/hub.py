"""Fan-out of candle, orders and status events to the SSE clients."""

import queue
import threading
from typing import Any, Callable

from .orders import Order

QUEUE_SIZE = 1000


class Client:  # pylint: disable=too-few-public-methods
    """One SSE stream, viewing one pair and interval."""

    def __init__(self, pair: str, interval: int):
        self.pair = pair
        self.interval = interval
        self.queue: queue.Queue = queue.Queue(maxsize=QUEUE_SIZE)
        self.dropped = False


class Hub:
    """Holds the SSE clients' queues and the latest status."""

    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.clients: list[Client] = []
        self.status: dict[str, Any] = {}

    def subscribe(self, pair: str, interval: int) -> Client:
        client = Client(pair, interval)
        with self.lock:
            self.clients.append(client)
        return client

    def unsubscribe(self, client: Client) -> None:
        with self.lock:
            if client in self.clients:
                self.clients.remove(client)

    def count(self) -> int:
        with self.lock:
            return len(self.clients)

    def _put(self, client: Client, event: str, data: Any) -> None:
        """The caller holds the lock. A client too slow to keep up is
        dropped; its browser reconnects and catches up."""
        try:
            client.queue.put_nowait((event, data))
        except queue.Full:
            client.dropped = True
            self.clients.remove(client)

    def publish_candle(self, pair: str, interval: int, candle: dict) -> None:
        with self.lock:
            for c in list(self.clients):
                if c.pair == pair and c.interval == interval:
                    self._put(c, "candle", candle)

    def publish_orders(
        self,
        pairs: set[str],
        open_for: Callable[[str], list[dict]],
        closed: list[Order],
    ) -> None:
        """Tell the clients viewing these pairs: open is each pair's full
        list of open orders, closed the orders newly finished."""
        with self.lock:
            targets = [c for c in self.clients if c.pair in pairs]
        lists = {pair: open_for(pair) for pair in {c.pair for c in targets}}
        with self.lock:
            for c in targets:
                if c not in self.clients:
                    continue
                self._put(
                    c,
                    "orders",
                    {
                        "open": lists[c.pair],
                        "closed": [
                            o.to_json() for o in closed if o.pair == c.pair
                        ],
                    },
                )

    def publish_status(self, status: dict) -> None:
        """Tell every client, if the status changed."""
        with self.lock:
            if status == self.status:
                return
            self.status = dict(status)
            for c in list(self.clients):
                self._put(c, "status", self.status)

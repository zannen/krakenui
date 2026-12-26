"""PublicFeed: live candles from the WebSocket ohlc channel, and CandleSync,
which fetches candle history over REST into the store."""

import logging
import threading
import time
from typing import Callable

from .errors import APIError, UnreachableError
from .hub import Hub
from .kraken import KrakenClient
from .orders import parse_time
from .store import CandleRow, Store
from .ws import WSRunner

log = logging.getLogger("krakenui.public")

URL = "wss://ws.kraken.com/v2"
GRACE_SECONDS = 60

Key = tuple[str, int]  # (pair id, interval)


def candle_json(row: CandleRow) -> dict:
    return {
        "time": row[0],
        "open": row[1],
        "high": row[2],
        "low": row[3],
        "close": row[4],
        "volume": row[6],
    }


class CandleSync:
    """Fetches only the candles not already stored: REST OHLC since the
    `last` saved for the pair and interval. Remembers the forming candle
    from REST in memory; it is never stored."""

    def __init__(self, client: KrakenClient, store: Store):
        self.client = client
        self.store = store
        self.lock = threading.Lock()
        self.forming: dict[Key, CandleRow] = {}

    def sync(self, pair: str, interval: int) -> None:
        key = f"ohlc:{pair}:{interval}"
        since = self.store.get_state(key)
        rows, last = self.client.ohlc(pair, interval, since)
        complete = [r for r in rows[:-1] if r[0] <= last]
        self.store.upsert_candles(pair, interval, complete, "rest")
        with self.lock:
            if rows:
                self.forming[(pair, interval)] = rows[-1]
        self.store.set_state(key, last)

    def forming_candle(self, pair: str, interval: int) -> CandleRow | None:
        with self.lock:
            return self.forming.get((pair, interval))


class PublicFeed:  # pylint: disable=too-many-instance-attributes
    """One connection to Kraken's public WebSocket. Subscribes to ohlc for
    a (pair, interval) when its first viewer arrives, and unsubscribes 60s
    after the last one leaves."""

    def __init__(  # pylint: disable=too-many-arguments
        self,
        client: KrakenClient,
        store: Store,
        hub: Hub,
        sync: CandleSync,
        on_status: Callable[[str], None],
        reconcile_minutes: float = 10,
        clock: Callable[[], float] = time.monotonic,
        runner: WSRunner | None = None,
    ):
        self.client = client
        self.store = store
        self.hub = hub
        self.sync = sync
        self.clock = clock
        self.reconcile_seconds = reconcile_minutes * 60
        self.last_reconcile = clock()
        self.lock = threading.Lock()
        self.viewers: dict[Key, int] = {}
        self.subscribed: set[Key] = set()
        self.unsub_at: dict[Key, float] = {}
        self.forming: dict[Key, CandleRow] = {}
        self.runner = runner or WSRunner(
            "public", URL, self, on_status, lambda problems: None
        )

    def start(self) -> None:
        self.runner.start()

    def stop(self) -> None:
        self.runner.stop()

    def _symbol(self, pair: str) -> str | None:
        info = self.client.pairs.get(pair)
        return info.ws_symbol if info else None

    def _send_ohlc(self, method: str, keys: list[Key]) -> None:
        by_interval: dict[int, list[str]] = {}
        for pair, interval in keys:
            symbol = self._symbol(pair)
            if symbol:
                by_interval.setdefault(interval, []).append(symbol)
        for interval, symbols in by_interval.items():
            params: dict[str, object] = {
                "channel": "ohlc",
                "symbol": symbols,
                "interval": interval,
            }
            if method == "subscribe":
                params["snapshot"] = True
            self.runner.send({"method": method, "params": params})

    # viewers

    def add_viewer(self, pair: str, interval: int) -> None:
        key = (pair, interval)
        with self.lock:
            self.viewers[key] = self.viewers.get(key, 0) + 1
            self.unsub_at.pop(key, None)
            if key in self.subscribed:
                return
            self.subscribed.add(key)
        log.info("subscribing to %s %dm", pair, interval)
        self._send_ohlc("subscribe", [key])

    def remove_viewer(self, pair: str, interval: int) -> None:
        key = (pair, interval)
        with self.lock:
            count = self.viewers.get(key, 0) - 1
            if count > 0:
                self.viewers[key] = count
                return
            self.viewers.pop(key, None)
            if key in self.subscribed:
                self.unsub_at[key] = self.clock() + GRACE_SECONDS

    def tick(self) -> None:
        """Called every second or so: unsubscribe where the grace period
        is over, and reconcile with REST when it is due."""
        now = self.clock()
        with self.lock:
            done = [k for k, t in self.unsub_at.items() if t <= now]
            for key in done:
                del self.unsub_at[key]
                self.subscribed.discard(key)
                self.forming.pop(key, None)
        if done:
            log.info("unsubscribing from %s", done)
            self._send_ohlc("unsubscribe", done)
        if now - self.last_reconcile >= self.reconcile_seconds:
            self.last_reconcile = now
            self.catch_up()

    def catch_up(self) -> None:
        """REST OHLC for each subscription: fills gaps and replaces
        candles that came from the WebSocket."""
        with self.lock:
            keys = list(self.subscribed)
        for pair, interval in keys:
            try:
                self.sync.sync(pair, interval)
            except (APIError, UnreachableError) as e:
                log.warning("REST sync of %s %dm: %s", pair, interval, e)

    def forming_candle(self, pair: str, interval: int) -> CandleRow | None:
        with self.lock:
            return self.forming.get((pair, interval))

    # WebSocket

    def on_open(self, runner: WSRunner, reconnect: bool) -> None:
        runner.send(
            {
                "method": "subscribe",
                "params": {"channel": "instrument", "snapshot": True},
            }
        )
        with self.lock:
            keys = list(self.subscribed)
        if keys:
            self._send_ohlc("subscribe", keys)
        if reconnect:
            threading.Thread(target=self.catch_up, daemon=True).start()

    def on_message(self, runner: WSRunner, msg: dict) -> None:
        del runner
        channel = msg.get("channel")
        if channel == "ohlc":
            self._ohlc(msg)
        elif channel == "instrument" and msg.get("type") == "snapshot":
            self.client.set_instruments(msg["data"].get("pairs", []))
        elif msg.get("method") in ("subscribe", "unsubscribe"):
            if not msg.get("success", True):
                log.warning(
                    "%s failed: %s", msg.get("method"), msg.get("error")
                )

    def _ohlc(self, msg: dict) -> None:
        items = []
        for d in msg.get("data", []):
            pair = self.client.resolve(d.get("symbol", ""))
            begin = parse_time(d.get("interval_begin"))
            if pair is None or begin is None:
                continue
            row: CandleRow = (
                int(begin),
                float(d["open"]),
                float(d["high"]),
                float(d["low"]),
                float(d["close"]),
                float(d.get("vwap", 0.0)),
                float(d.get("volume", 0.0)),
                int(d.get("trades", 0)),
            )
            items.append(((pair, int(d["interval"])), row))
        items.sort(key=lambda kr: kr[1][0])
        newest = {key: row for key, row in items}
        for key, row in items:
            self._candle(key, row, publish=row is newest[key])

    def _candle(self, key: Key, row: CandleRow, publish: bool) -> None:
        with self.lock:
            if key not in self.subscribed:
                return
            prev = self.forming.get(key)
            if prev is not None and row[0] < prev[0]:
                return  # older than the forming candle
            self.forming[key] = row
        if prev is not None and row[0] > prev[0]:
            # the previous candle is complete
            self.store.upsert_candles(key[0], key[1], [prev], "ws")
        if publish:
            self.hub.publish_candle(key[0], key[1], candle_json(row))

"""App: builds the components, starts and stops the feeds as the API key
check passes or fails, and assembles the JSON API's data."""

import logging
import threading
import time
from typing import Any, Callable

from .backfill import Backfill
from .config import Config
from .errors import APIError, UnreachableError
from .hub import Hub
from .keycheck import KeyChecker, describe
from .kraken import KrakenClient
from .orders import Order, shows_closed
from .private_feed import PrivateFeed
from .public_feed import CandleSync, PublicFeed, candle_json
from .store import Store, with_gaps

log = logging.getLogger("krakenui")

RECENT_ORDER_DAYS = 30
CANDLE_COLUMNS = ("time", "open", "high", "low", "close", "volume")


class App:  # pylint: disable=too-many-instance-attributes
    """Everything the server needs, wired together."""

    def __init__(  # pylint: disable=too-many-arguments
        self,
        cfg: Config,
        store: Store,
        client: KrakenClient,
        public: Callable[["App"], PublicFeed] | None = None,
        private: Callable[["App"], PrivateFeed] | None = None,
        wall: Callable[[], float] = time.time,
    ):
        self.cfg = cfg
        self.store = store
        self.client = client
        self.wall = wall
        self.hub = Hub()
        self.checker = KeyChecker(client)
        self.sync = CandleSync(client, store)
        self.lock = threading.RLock()
        self.feeds = {"public": "stopped", "private": "stopped"}
        self.backfilling = False
        self.started = False
        self.stopping = threading.Event()
        client.on_rate_limit = lambda limited: self.publish_status()
        self.public = (public or self._public)(self)
        self.private = (private or self._private)(self)
        self.backfill = Backfill(
            client, store, self._set_backfilling, self._backfilled
        )

    @staticmethod
    def _public(app: "App") -> PublicFeed:
        return PublicFeed(
            app.client,
            app.store,
            app.hub,
            app.sync,
            lambda s: app.set_feed("public", s),
            reconcile_minutes=app.cfg.reconcile_minutes,
        )

    @staticmethod
    def _private(app: "App") -> PrivateFeed:
        return PrivateFeed(
            app.client,
            app.store,
            app.hub,
            lambda s: app.set_feed("private", s),
            app.on_fatal,
        )

    @classmethod
    def create(cls, cfg: Config) -> "App":
        store = Store(cfg.store_path)
        client = KrakenClient.create(
            store, cfg.key, cfg.secret, cache_seconds=cfg.cache_seconds
        )
        return cls(cfg, store, client)

    # status

    @property
    def problems(self) -> list[str]:
        return list(self.checker.problems or [])

    def status(self) -> dict[str, Any]:
        with self.lock:
            return {
                "feeds": dict(self.feeds),
                "problems": describe(self.problems),
                "backfilling": self.backfilling,
                "rate_limited": self.client.rate_limited,
            }

    def publish_status(self) -> None:
        self.hub.publish_status(self.status())

    def set_feed(self, name: str, state: str) -> None:
        with self.lock:
            self.feeds[name] = state
        self.publish_status()

    def _set_backfilling(self, running: bool) -> None:
        with self.lock:
            self.backfilling = running
        self.publish_status()

    def _backfilled(self, orders: list[Order]) -> None:
        self.hub.publish_orders(
            {o.pair for o in orders},
            self.private.open_for,
            [o for o in orders if shows_closed(o)],
        )

    # lifecycle

    def startup(self) -> None:
        """Load the pairs, check the key, and start the feeds if it
        passes. Never raises for Kraken problems: they become problems
        shown on the page."""
        self._load_pairs()
        if not self.checker.check():
            self.start_feeds()
        else:
            self.publish_status()
        threading.Thread(
            target=self._maintain, name="maintain", daemon=True
        ).start()

    def _load_pairs(self) -> None:
        try:
            self.client.load_pairs()
        except (APIError, UnreachableError) as e:
            log.warning("cannot load asset pairs: %s", e)

    def start_feeds(self) -> None:
        with self.lock:
            if self.started:
                return
            self.started = True
        log.info("starting feeds")
        self.public.start()
        self.private.start()
        self.backfill.start()
        self.publish_status()

    def stop_feeds(self) -> None:
        with self.lock:
            if not self.started:
                return
            self.started = False
        log.info("stopping feeds")
        self.public.stop()
        self.private.stop()
        self.backfill.stop()

    def on_fatal(self, problems: list[str]) -> None:
        """A feed found a key problem, e.g. WebSocket permission removed."""
        self.checker.report(problems)
        threading.Thread(target=self._fatal_stop, daemon=True).start()

    def _fatal_stop(self) -> None:
        self.stop_feeds()
        with self.lock:
            self.feeds = {"public": "stopped", "private": "error"}
        self.publish_status()

    def recheck(self, force: bool = False) -> list[str]:
        if not self.client.pairs:
            self._load_pairs()
        problems = self.checker.check() if force else self.checker.recheck()
        if problems:
            self.stop_feeds()
        else:
            self.start_feeds()
        self.publish_status()
        return problems

    def _maintain(self) -> None:
        while not self.stopping.wait(1):
            try:
                self.public.tick()
                self.private.tick()
                if self.checker.should_retry():
                    self.recheck(force=True)
            except Exception:  # pylint: disable=broad-exception-caught
                log.exception("maintenance")

    def shutdown(self) -> None:
        self.stopping.set()
        self.stop_feeds()

    # data for the JSON API

    def pairs(self) -> list[dict]:
        since = self.wall() - RECENT_ORDER_DAYS * 86400
        with_orders = self.private.open_pairs() | self.store.pairs_with_orders(
            since
        )
        out = [
            {**p.to_json(), "has_orders": p.pair_id in with_orders}
            for p in self.client.chart_pairs()
        ]
        out.sort(key=lambda p: (not p["has_orders"], p["wsname"]))
        return out

    def candles(
        self,
        pair: str,
        interval: int,
        after: int | None = None,
        before: int | None = None,
    ) -> dict:
        """Raises APIError or UnreachableError if Kraken fails and nothing
        is stored."""
        error: Exception | None = None
        if before is None:
            try:
                self.sync.sync(pair, interval)
            except (APIError, UnreachableError) as e:
                log.warning("candles for %s %dm: %s", pair, interval, e)
                error = e
        rows = self.store.candles(
            pair, interval, self.cfg.max_candles, after=after, before=before
        )
        candles = [dict(zip(CANDLE_COLUMNS, r)) for r in rows]
        if before is None:
            forming = self.public.forming_candle(
                pair, interval
            ) or self.sync.forming_candle(pair, interval)
            if forming and (not candles or forming[0] > candles[-1]["time"]):
                if after is None or forming[0] >= after:
                    candles.append(candle_json(forming))
        # False when Kraken couldn't be asked (e.g. rate limited): the
        # stored candles may have a gap, so the page asks again later
        synced = error is None
        if not candles:
            if error is not None:
                raise error
            return {"candles": [], "more_before": False, "synced": synced}
        older = self.store.candle_time_near(
            pair, interval, candles[0]["time"], older=True
        )
        newer = (
            self.store.candle_time_near(
                pair, interval, candles[-1]["time"], older=False
            )
            if before is not None
            else None
        )
        # neighbours either side, so gaps at the edges are marked too
        seq = [{"time": older, "open": None}] if older is not None else []
        seq += candles
        if newer is not None:
            seq.append({"time": newer, "open": None})
        out = with_gaps(seq, interval)
        if older is not None:
            out = out[1:]
        if newer is not None:
            out = out[:-1]
        return {
            "candles": out,
            "more_before": older is not None,
            "synced": synced,
        }

    def orders(
        self, pair: str, since: float, until: float | None = None
    ) -> dict:
        closed = self.store.closed_orders(pair, since, until)
        return {
            "open": self.private.open_for(pair),
            "closed": [o.to_json() for o in closed if shows_closed(o)],
            "backfilling": self.backfilling,
        }

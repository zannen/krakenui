"""KrakenClient: Kraken's REST API with caching, rate limiting and the
mapping between Kraken's names for a pair."""

import dataclasses
import json
import logging
import threading
import time
import urllib.error
from typing import Any, Callable

import requests

from .errors import APIError, RateLimitedError, UnreachableError
from .kapi import KAPI
from .store import CandleRow, Store

log = logging.getLogger("krakenui.kraken")

RATE_LIMIT_ERROR = "EAPI:Rate limit exceeded"
# Kraken's per-key call counter on a starter account: it may reach 15 and
# goes down by 0.33 a second
COUNTER_MAX = 15.0
COUNTER_DECAY = 0.33
COST = {"ClosedOrders": 2.0, "QueryOrders": 2.0}
BACKOFF_FIRST = 5.0
BACKOFF_MAX = 120.0
PAIRS_MAX_AGE = 86400
# Kraken's legacy asset codes -> WebSocket v2 codes
LEGACY_ASSETS = {"XBT": "BTC", "XDG": "DOGE"}


@dataclasses.dataclass(frozen=True)
class PairInfo:  # pylint: disable=too-many-instance-attributes
    """One pair, with its names and decimal places."""

    pair_id: str  # XXBTZUSD
    altname: str  # XBTUSD
    wsname: str  # XBT/USD
    ws_symbol: str | None  # BTC/USD
    base: str  # XBT
    quote: str  # USD
    pair_decimals: int
    lot_decimals: int

    def to_json(self) -> dict:
        return {
            "altname": self.altname,
            "wsname": self.wsname,
            "symbol": self.ws_symbol,
            "base": self.base,
            "quote": self.quote,
            "pair_decimals": self.pair_decimals,
            "lot_decimals": self.lot_decimals,
        }


def v2_symbol(wsname: str) -> str:
    """REST wsname (XBT/USD) -> the WebSocket v2 symbol it most likely has
    (BTC/USD)."""
    return "/".join(LEGACY_ASSETS.get(a, a) for a in wsname.split("/"))


class KrakenClient:  # pylint: disable=too-many-instance-attributes
    """The only way to Kraken's REST API: one call at a time, public
    replies cached, private calls paced to stay within the rate limit."""

    def __init__(  # pylint: disable=too-many-arguments
        self,
        store: Store,
        kapi: Any,
        cache_seconds: float = 15,
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], None] = time.sleep,
        wall: Callable[[], float] = time.time,
    ):
        self.store = store
        self.krak = kapi
        self.cache_seconds = cache_seconds
        self.clock, self.sleep, self.wall = clock, sleep, wall
        self.lock = threading.Lock()  # one REST call at a time
        self.private_lock = threading.Lock()  # one private call waiting
        self.cache: dict[tuple, tuple[float, Any]] = {}
        self.counter = 0.0
        self.counter_at = clock()
        self.backoff = 0.0
        self.backoff_until = 0.0
        self.on_rate_limit: Callable[[bool], None] = lambda limited: None
        self.pairs_lock = threading.Lock()
        self.pairs: dict[str, PairInfo] = {}
        self.lookup: dict[str, str] = {}
        self.raw_pairs: dict[str, dict] = {}
        self.instruments: dict[tuple[str, str], str] = {}

    @classmethod
    def create(cls, store: Store, key: str, secret: str, **kwargs):
        return cls(store, KAPI(key, secret), **kwargs)

    @property
    def rate_limited(self) -> bool:
        return self.clock() < self.backoff_until

    # calls

    def _query(self, func, method: str, data: dict | None) -> Any:
        """One call: unwraps Kraken's errors and logs slow calls. The
        caller holds self.lock."""
        now = self.clock()
        if now < self.backoff_until:
            raise RateLimitedError(self.backoff_until - now)
        log.debug("query %s", method)
        start = self.clock()
        try:
            reply = func(method, data)
        except (
            requests.RequestException,
            urllib.error.URLError,
            OSError,
        ) as e:
            raise UnreachableError(f"{method}: {e}") from e
        except ValueError as e:  # not JSON
            raise APIError(f"{method}: bad response") from e
        taken = self.clock() - start
        if taken > 1.0:
            log.warning("slow query: %s took %.1fs", method, taken)
        errors = reply.get("error") or []
        if RATE_LIMIT_ERROR in errors:
            self.backoff = min(
                BACKOFF_MAX, self.backoff * 2 if self.backoff else 1
            )
            self.backoff = max(self.backoff, BACKOFF_FIRST)
            self.backoff_until = self.clock() + self.backoff
            log.warning("rate limited, backing off %.0fs", self.backoff)
            self.on_rate_limit(True)
            raise RateLimitedError(self.backoff)
        if errors:
            raise APIError(f"{method}: " + ", ".join(errors), list(errors))
        if "result" not in reply:
            raise APIError(f"{method}: no result in reply")
        if self.backoff:
            self.backoff = 0.0
            self.on_rate_limit(False)
        return reply["result"]

    def public(self, method: str, data: dict | None = None) -> Any:
        """A cached public call."""
        key = (method, json.dumps(data or {}, sort_keys=True))
        hit = self.cache.get(key)
        if hit and hit[0] > self.clock():
            return hit[1]
        with self.lock:
            result = self._query(self.krak.query_public, method, data)
            now = self.clock()
            self.cache = {k: v for k, v in self.cache.items() if v[0] > now}
            self.cache[key] = (now + self.cache_seconds, result)
        return result

    def private(self, method: str, data: dict | None = None) -> Any:
        """A private call, paced so that Kraken's call counter (as we
        estimate it) doesn't overflow."""
        cost = COST.get(method, 1.0)
        with self.private_lock:
            now = self.clock()
            self.counter = max(
                0.0, self.counter - (now - self.counter_at) * COUNTER_DECAY
            )
            self.counter_at = now
            wait = (self.counter + cost - COUNTER_MAX) / COUNTER_DECAY
            if wait > 0:
                self.sleep(wait)
                self.counter = COUNTER_MAX - cost
                self.counter_at = self.clock()
            self.counter += cost
            with self.lock:
                return self._query(
                    self.krak.query_private, method, dict(data or {})
                )

    # REST endpoints

    def ohlc(
        self, pair_id: str, interval: int, since: int | None = None
    ) -> tuple[list[CandleRow], int]:
        """Up to 720 most recent candles (oldest first, the last one still
        forming) and Kraken's `last`, the `since` to use next time."""
        data: dict[str, Any] = {"pair": pair_id, "interval": interval}
        if since is not None:
            data["since"] = since
        result = self.public("OHLC", data)
        key = next(k for k in result if k != "last")
        rows: list[CandleRow] = [
            (
                int(r[0]),
                float(r[1]),
                float(r[2]),
                float(r[3]),
                float(r[4]),
                float(r[5]),
                float(r[6]),
                int(r[7]),
            )
            for r in result[key]
        ]
        return rows, int(result["last"])

    def ws_token(self) -> str:
        return str(self.private("GetWebSocketsToken")["token"])

    def open_orders(self) -> dict:
        return dict(self.private("OpenOrders")["open"])

    def closed_orders(
        self, ofs: int = 0, start: float | None = None
    ) -> tuple[dict, int]:
        """A page of 50 finished orders, newest first, and the total."""
        data: dict[str, Any] = {"ofs": ofs}
        if start is not None:
            data["start"] = int(start)
            data["closetime"] = "close"
        result = self.private("ClosedOrders", data)
        return result.get("closed", {}), int(result.get("count", 0))

    def query_orders(self, txids: list[str]) -> dict:
        return dict(self.private("QueryOrders", {"txid": ",".join(txids)}))

    # pairs

    def load_pairs(self) -> None:
        """Asset pairs from the store, refreshed from Kraken when more than
        a day old. Keeps the stored ones if Kraken can't be reached."""
        stored, fetched_at = self.store.load_asset_pairs()
        raw = {p["pair_id"]: p["raw"] for p in stored}
        symbols = {p["pair_id"]: p["ws_symbol"] for p in stored}
        if fetched_at is None or self.wall() - fetched_at > PAIRS_MAX_AGE:
            try:
                raw = self.public("AssetPairs")
            except (APIError, UnreachableError) as e:
                if not raw:
                    raise
                log.warning("using stored asset pairs: %s", e)
            else:
                symbols = {}
                fetched_at = int(self.wall())
        self._set_pairs(raw, symbols)
        if fetched_at is not None:
            self._save_pairs(fetched_at)

    def _set_pairs(self, raw: dict, symbols: dict) -> None:
        with self.pairs_lock:
            self.raw_pairs = {
                pid: p for pid, p in raw.items() if p.get("wsname")
            }
            self._build(symbols)

    def _build(self, symbols: dict) -> None:
        """Build pairs and lookup; the caller holds pairs_lock."""
        known = set(self.instruments.values())
        pairs, lookup = {}, {}
        for pid, p in self.raw_pairs.items():
            wsname = p["wsname"]
            symbol = symbols.get(pid)
            if known:
                guess = v2_symbol(wsname)
                if guess in known:
                    symbol = guess
                else:
                    base, _, quote = guess.partition("/")
                    symbol = self.instruments.get((base, quote))
                    if symbol is None:
                        log.info("no WebSocket symbol for %s", wsname)
            elif pid not in symbols:  # stored None: known to have none
                symbol = v2_symbol(wsname)
            base, _, quote = wsname.partition("/")
            info = PairInfo(
                pair_id=pid,
                altname=p.get("altname", pid),
                wsname=wsname,
                ws_symbol=symbol,
                base=base,
                quote=quote,
                pair_decimals=int(p.get("pair_decimals", 5)),
                lot_decimals=int(p.get("lot_decimals", 8)),
            )
            pairs[pid] = info
            for name in (pid, info.altname, wsname, symbol):
                if name:
                    lookup[name] = pid
        self.pairs, self.lookup = pairs, lookup

    def _save_pairs(self, fetched_at: int) -> None:
        with self.pairs_lock:
            rows = [
                {
                    "pair_id": pid,
                    "altname": p.altname,
                    "wsname": p.wsname,
                    "ws_symbol": p.ws_symbol,
                    "raw": self.raw_pairs[pid],
                }
                for pid, p in self.pairs.items()
            ]
        self.store.save_asset_pairs(rows, fetched_at)

    def set_instruments(self, pairs: list[dict]) -> None:
        """The WebSocket instrument channel's pairs ({symbol, base, quote})
        give each pair its v2 symbol."""
        with self.pairs_lock:
            self.instruments = {
                (p["base"], p["quote"]): p["symbol"]
                for p in pairs
                if p.get("symbol")
            }
            self._build({})
        _, fetched_at = self.store.load_asset_pairs()
        self._save_pairs(fetched_at or int(self.wall()))

    def resolve(self, name: str) -> str | None:
        """Any of Kraken's names for a pair -> its pair id."""
        return self.lookup.get(name)

    def pair(self, name: str) -> PairInfo | None:
        pid = self.lookup.get(name)
        return self.pairs.get(pid) if pid else None

    def chart_pairs(self) -> list[PairInfo]:
        """Pairs that can be charted: those with a WebSocket symbol."""
        return [p for p in self.pairs.values() if p.ws_symbol]

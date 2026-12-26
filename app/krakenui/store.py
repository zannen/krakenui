"""The SQLite store: completed candles, closed orders, sync progress and
asset pairs, so that nothing is fetched from Kraken twice."""

import itertools
import json
import os
import sqlite3
import threading
import time
from typing import Any, Iterable

from .orders import Order

# (time, open, high, low, close, vwap, volume, count)
CandleRow = tuple[int, float, float, float, float, float, float, int]

_memory_ids = itertools.count()

# Append only: never edit a migration once it is on main; fix mistakes
# with a new one.
MIGRATIONS: list[list[str]] = [
    # 1: the first schema
    [
        "CREATE TABLE candles ("
        " pair TEXT NOT NULL, interval INTEGER NOT NULL,"
        " time INTEGER NOT NULL,"
        " open REAL, high REAL, low REAL, close REAL, vwap REAL,"
        " volume REAL, count INTEGER,"
        " source TEXT NOT NULL,"
        " PRIMARY KEY (pair, interval, time)) WITHOUT ROWID",
        "CREATE TABLE closed_orders ("
        " txid TEXT PRIMARY KEY, pair TEXT NOT NULL, closetm REAL NOT NULL,"
        " side TEXT, ordertype TEXT, status TEXT,"
        " price REAL, price2 REAL, volume REAL, vol_exec REAL, opentm REAL,"
        " source TEXT NOT NULL, raw TEXT NOT NULL)",
        "CREATE INDEX closed_orders_pair_closetm"
        " ON closed_orders (pair, closetm)",
        "CREATE TABLE sync_state (key TEXT PRIMARY KEY, value TEXT NOT NULL)",
        "CREATE TABLE asset_pairs ("
        " pair_id TEXT PRIMARY KEY, altname TEXT, wsname TEXT,"
        " ws_symbol TEXT, raw TEXT NOT NULL, fetched_at INTEGER NOT NULL)",
    ],
]


def _create_private(path: str) -> None:
    """Make the database's directory (0700) and file (0600) if missing:
    it holds your order history."""
    directory = os.path.dirname(path)
    if directory:
        os.makedirs(directory, mode=0o700, exist_ok=True)
    fd = os.open(path, os.O_CREAT | os.O_WRONLY, 0o600)
    os.close(fd)


class Store:
    """One connection per thread, WAL mode, and one lock for all writes."""

    def __init__(self, path: str):
        if path == ":memory:":
            # shared between this store's threads, separate from other
            # stores'; the keeper connection keeps it alive
            self.uri = (
                f"file:krakenui-{os.getpid()}-{next(_memory_ids)}"
                "?mode=memory&cache=shared"
            )
        else:
            _create_private(path)
            self.uri = "file:" + path
        self.path = path
        self.write_lock = threading.Lock()
        self.local = threading.local()
        self.keeper = self._connect()
        if path != ":memory:":
            self.keeper.execute("PRAGMA journal_mode = WAL")
        self._migrate()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(
            self.uri, uri=True, timeout=60, isolation_level=None
        )
        conn.execute("PRAGMA synchronous = NORMAL")
        return conn

    @property
    def conn(self) -> sqlite3.Connection:
        conn = getattr(self.local, "conn", None)
        if conn is None:
            conn = self._connect()
            self.local.conn = conn
        return conn

    def _write(self, sql: str, rows: Iterable[tuple] | tuple = ()) -> None:
        """One statement (or one per row, given a list), in a transaction
        under the write lock."""
        with self.write_lock:
            conn = self.conn
            conn.execute("BEGIN IMMEDIATE")
            try:
                if isinstance(rows, tuple):
                    conn.execute(sql, rows)
                else:
                    conn.executemany(sql, rows)
            except BaseException:
                conn.execute("ROLLBACK")
                raise
            conn.execute("COMMIT")

    def _migrate(self) -> None:
        conn = self.keeper
        with self.write_lock:
            conn.execute("BEGIN IMMEDIATE")
            try:
                conn.execute(
                    "CREATE TABLE IF NOT EXISTS schema_version"
                    " (version INTEGER NOT NULL)"
                )
                row = conn.execute(
                    "SELECT version FROM schema_version"
                ).fetchone()
                version = row[0] if row else 0
                if version > len(MIGRATIONS):
                    raise RuntimeError(
                        f"{self.path} has schema version {version}, made "
                        "by a newer version of krakenui"
                    )
                for step in MIGRATIONS[version:]:
                    for statement in step:
                        conn.execute(statement)
                conn.execute("DELETE FROM schema_version")
                conn.execute(
                    "INSERT INTO schema_version VALUES (?)",
                    (len(MIGRATIONS),),
                )
            except BaseException:
                conn.execute("ROLLBACK")
                raise
            conn.execute("COMMIT")

    def close(self) -> None:
        conn = getattr(self.local, "conn", None)
        if conn is not None:
            conn.close()
            self.local.conn = None
        self.keeper.close()

    # candles

    def upsert_candles(
        self, pair: str, interval: int, rows: list[CandleRow], source: str
    ) -> None:
        """Save completed candles. REST candles replace any; WebSocket
        candles never replace a REST one."""
        if not rows:
            return
        sql = (
            "INSERT INTO candles (pair, interval, time, open, high, low,"
            " close, vwap, volume, count, source)"
            " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)"
            " ON CONFLICT (pair, interval, time) DO UPDATE SET"
            " open = excluded.open, high = excluded.high,"
            " low = excluded.low, close = excluded.close,"
            " vwap = excluded.vwap, volume = excluded.volume,"
            " count = excluded.count, source = excluded.source"
        )
        if source == "ws":
            sql += " WHERE candles.source = 'ws'"
        self._write(sql, [(pair, interval, *r, source) for r in rows])

    def candles(
        self,
        pair: str,
        interval: int,
        limit: int,
        after: int | None = None,
        before: int | None = None,
    ) -> list[tuple]:
        """Stored candles as (time, open, high, low, close, volume), oldest
        first: the newest `limit` of them, or the oldest `limit` from
        `after` on, or the newest `limit` older than `before`."""
        cols = "time, open, high, low, close, volume"
        where, args = "pair = ? AND interval = ?", [pair, interval]
        if after is not None:
            rows = self.conn.execute(
                f"SELECT {cols} FROM candles WHERE {where} AND time >= ?"
                " ORDER BY time LIMIT ?",
                (*args, after, limit),
            ).fetchall()
            return rows
        if before is not None:
            where += " AND time < ?"
            args.append(before)
        rows = self.conn.execute(
            f"SELECT {cols} FROM candles WHERE {where}"
            " ORDER BY time DESC LIMIT ?",
            (*args, limit),
        ).fetchall()
        rows.reverse()
        return rows

    def candle_time_near(
        self, pair: str, interval: int, t: int, older: bool
    ) -> int | None:
        """The time of the newest stored candle before t (older) or the
        oldest one after t."""
        op, order = ("<", "DESC") if older else (">", "ASC")
        row = self.conn.execute(
            f"SELECT time FROM candles WHERE pair = ? AND interval = ?"
            f" AND time {op} ? ORDER BY time {order} LIMIT 1",
            (pair, interval, t),
        ).fetchone()
        return row[0] if row else None

    # closed orders

    def upsert_orders(
        self, items: list[tuple[Order, dict]], source: str
    ) -> None:
        """Save finished orders with Kraken's record of them. REST rows
        replace any; WebSocket rows never replace a REST one."""
        rows = [
            (
                o.id,
                o.pair,
                o.closetm if o.closetm is not None else time.time(),
                o.side,
                o.ordertype,
                o.status,
                o.price,
                o.price2,
                o.volume,
                o.vol_exec,
                o.opentm,
                source,
                json.dumps(raw, separators=(",", ":")),
            )
            for o, raw in items
        ]
        if not rows:
            return
        sql = (
            "INSERT INTO closed_orders (txid, pair, closetm, side,"
            " ordertype, status, price, price2, volume, vol_exec, opentm,"
            " source, raw) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)"
            " ON CONFLICT (txid) DO UPDATE SET pair = excluded.pair,"
            " closetm = excluded.closetm, side = excluded.side,"
            " ordertype = excluded.ordertype, status = excluded.status,"
            " price = excluded.price, price2 = excluded.price2,"
            " volume = excluded.volume, vol_exec = excluded.vol_exec,"
            " opentm = excluded.opentm, source = excluded.source,"
            " raw = excluded.raw"
        )
        if source == "ws":
            sql += " WHERE closed_orders.source = 'ws'"
        self._write(sql, rows)

    def closed_orders(
        self, pair: str, since: float, until: float | None = None
    ) -> list[Order]:
        sql = (
            "SELECT txid, pair, side, ordertype, price, price2, volume,"
            " vol_exec, status, opentm, closetm FROM closed_orders"
            " WHERE pair = ? AND closetm >= ?"
        )
        args: list[Any] = [pair, since]
        if until is not None:
            sql += " AND closetm < ?"
            args.append(until)
        rows = self.conn.execute(sql + " ORDER BY closetm", args).fetchall()
        return [Order(*r) for r in rows]

    def order_source(self, txid: str) -> str | None:
        row = self.conn.execute(
            "SELECT source FROM closed_orders WHERE txid = ?", (txid,)
        ).fetchone()
        return row[0] if row else None

    def newest_closetm(self) -> float | None:
        row = self.conn.execute(
            "SELECT MAX(closetm) FROM closed_orders"
        ).fetchone()
        return row[0] if row else None

    def pairs_with_orders(self, since: float) -> set[str]:
        """Pairs with an executed order that finished since then."""
        rows = self.conn.execute(
            "SELECT DISTINCT pair FROM closed_orders"
            " WHERE closetm >= ? AND vol_exec > 0",
            (since,),
        ).fetchall()
        return {r[0] for r in rows}

    # sync state

    def get_state(self, key: str, default: Any = None) -> Any:
        row = self.conn.execute(
            "SELECT value FROM sync_state WHERE key = ?", (key,)
        ).fetchone()
        return json.loads(row[0]) if row else default

    def set_state(self, key: str, value: Any) -> None:
        self._write(
            "INSERT OR REPLACE INTO sync_state (key, value) VALUES (?, ?)",
            (key, json.dumps(value)),
        )

    # asset pairs

    def save_asset_pairs(self, pairs: list[dict], fetched_at: int) -> None:
        """pairs: dicts with pair_id, altname, wsname, ws_symbol, raw."""
        with self.write_lock:
            conn = self.conn
            conn.execute("BEGIN IMMEDIATE")
            try:
                conn.execute("DELETE FROM asset_pairs")
                conn.executemany(
                    "INSERT INTO asset_pairs VALUES (?, ?, ?, ?, ?, ?)",
                    [
                        (
                            p["pair_id"],
                            p["altname"],
                            p["wsname"],
                            p["ws_symbol"],
                            json.dumps(p["raw"]),
                            fetched_at,
                        )
                        for p in pairs
                    ],
                )
            except BaseException:
                conn.execute("ROLLBACK")
                raise
            conn.execute("COMMIT")

    def load_asset_pairs(self) -> tuple[list[dict], int | None]:
        rows = self.conn.execute(
            "SELECT pair_id, altname, wsname, ws_symbol, raw, fetched_at"
            " FROM asset_pairs"
        ).fetchall()
        pairs = [
            {
                "pair_id": r[0],
                "altname": r[1],
                "wsname": r[2],
                "ws_symbol": r[3],
                "raw": json.loads(r[4]),
            }
            for r in rows
        ]
        return pairs, (min(r[5] for r in rows) if rows else None)


def with_gaps(candles: list[dict], interval: int) -> list[dict]:
    """Put a whitespace item ({time} only) at the start of each gap, so the
    chart shows a break instead of joining the candles either side."""
    step = interval * 60
    out: list[dict] = []
    for c in candles:
        if out and c["time"] - out[-1]["time"] > step and "open" in out[-1]:
            out.append({"time": out[-1]["time"] + step})
        out.append(c)
    return out

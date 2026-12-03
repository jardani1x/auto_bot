"""Saves everything the bot does in a small database file (SQLite).

Each mode (paper / demo / live) gets its own file in the `data` folder, so
pretend trades never get mixed up with real ones.
"""

from __future__ import annotations

import json
import sqlite3
import time
from contextlib import contextmanager
from pathlib import Path

SCHEMA = """
CREATE TABLE IF NOT EXISTS trades (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts REAL NOT NULL,            -- when it happened (seconds since 1970, UTC)
    side TEXT NOT NULL,          -- 'buy' or 'sell'
    symbol TEXT NOT NULL,
    qty REAL NOT NULL,           -- how many coins
    price REAL NOT NULL,         -- average price paid / received
    usdt REAL NOT NULL,          -- trade size in USDT before fees (cash paid for a buy)
    fee_usdt REAL NOT NULL,      -- fee, converted to USDT (already inside qty / proceeds)
    reason TEXT NOT NULL,        -- plain-English reason, e.g. 'DCA: scheduled buy'
    realized_pnl REAL,           -- profit/loss locked in by a sell (NULL for buys)
    order_id TEXT                -- OKX order id (empty in paper mode)
);
CREATE TABLE IF NOT EXISTS state (
    name TEXT PRIMARY KEY,
    value TEXT NOT NULL          -- JSON
);
CREATE TABLE IF NOT EXISTS events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts REAL NOT NULL,
    level TEXT NOT NULL,         -- 'info', 'warn' or 'error'
    message TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS snapshots (
    ts REAL PRIMARY KEY,
    price REAL NOT NULL,
    usdt REAL NOT NULL,          -- cash the bot can see
    coin REAL NOT NULL,          -- coins the bot bought and still holds
    value REAL NOT NULL          -- usdt + coin * price
);
"""


class Store:
    """A thin, friendly wrapper around one SQLite database file."""

    def __init__(self, path: Path):
        """Open (or create) the database file at `path`."""
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        # timeout: wait up to 10 s if the dashboard is reading at the same moment.
        self.db = sqlite3.connect(str(self.path), timeout=10)
        self.db.row_factory = sqlite3.Row
        self.db.execute("PRAGMA journal_mode=WAL")  # lets the dashboard read while the bot writes
        self.db.executescript(SCHEMA)
        self.db.commit()
        self._batch_depth = 0

    def _commit(self) -> None:
        """Save changes to disk now, unless we are inside a `batch()` block."""
        if self._batch_depth == 0:
            self.db.commit()

    @contextmanager
    def batch(self):
        """Group several changes so they are saved all together or not at all.

        Used when recording a trade: the trade, the new balances and the strategy's
        bookkeeping must never be half-saved (e.g. if the power goes out).
        """
        self._batch_depth += 1
        try:
            yield
        except BaseException:
            self._batch_depth -= 1
            if self._batch_depth == 0:
                self.db.rollback()
            raise
        self._batch_depth -= 1
        if self._batch_depth == 0:
            self.db.commit()

    def close(self) -> None:
        """Close the database file."""
        self.db.close()

    # ---- small saved values (balances, timers, grid lots) ----

    def get(self, name: str, default=None):
        """Read a saved value, or `default` if it was never saved."""
        row = self.db.execute("SELECT value FROM state WHERE name = ?", (name,)).fetchone()
        return json.loads(row["value"]) if row else default

    def set(self, name: str, value) -> None:
        """Save a value (any JSON-friendly Python value) under `name`."""
        self.db.execute(
            "INSERT INTO state(name, value) VALUES(?, ?) "
            "ON CONFLICT(name) DO UPDATE SET value = excluded.value",
            (name, json.dumps(value)),
        )
        self._commit()

    # ---- log of what happened ----

    def log(self, message: str, level: str = "info") -> None:
        """Write a line to the event log (also printed to the screen)."""
        stamp = time.strftime("%Y-%m-%d %H:%M:%S")
        print(f"[{stamp}] {level.upper():5} {message}", flush=True)
        self.db.execute(
            "INSERT INTO events(ts, level, message) VALUES(?, ?, ?)", (time.time(), level, message)
        )
        self._commit()

    def recent_events(self, limit: int = 30) -> list:
        """The newest log lines, newest first."""
        rows = self.db.execute("SELECT * FROM events ORDER BY id DESC LIMIT ?", (limit,))
        return [dict(r) for r in rows]

    # ---- trades ----

    def add_trade(self, trade: dict) -> int:
        """Record one finished trade and return its id."""
        cur = self.db.execute(
            "INSERT INTO trades(ts, side, symbol, qty, price, usdt, fee_usdt, reason, "
            "realized_pnl, order_id) VALUES(:ts, :side, :symbol, :qty, :price, :usdt, "
            ":fee_usdt, :reason, :realized_pnl, :order_id)",
            {"realized_pnl": None, "order_id": "", **trade},
        )
        self._commit()
        return cur.lastrowid

    def recent_trades(self, limit: int = 50) -> list:
        """The newest trades, newest first."""
        rows = self.db.execute("SELECT * FROM trades ORDER BY id DESC LIMIT ?", (limit,))
        return [dict(r) for r in rows]

    def spent_since(self, since_ts: float) -> float:
        """Total USDT paid for buys since `since_ts` (a buy's fee is taken from the coins)."""
        row = self.db.execute(
            "SELECT COALESCE(SUM(usdt), 0) AS s FROM trades "
            "WHERE side = 'buy' AND ts >= ?",
            (since_ts,),
        ).fetchone()
        return float(row["s"])

    def trade_totals(self) -> dict:
        """Counts and sums used by the dashboard's summary cards."""
        row = self.db.execute(
            "SELECT COUNT(*) AS n, "
            "COALESCE(SUM(CASE WHEN side='buy' THEN 1 ELSE 0 END), 0) AS buys, "
            "COALESCE(SUM(CASE WHEN side='sell' THEN 1 ELSE 0 END), 0) AS sells, "
            "COALESCE(SUM(CASE WHEN realized_pnl > 0 THEN 1 ELSE 0 END), 0) AS wins, "
            "COALESCE(SUM(fee_usdt), 0) AS fees, "
            "COALESCE(SUM(realized_pnl), 0) AS realized "
            "FROM trades"
        ).fetchone()
        return dict(row)

    # ---- balance history for the chart ----

    def add_snapshot(self, ts: float, price: float, usdt: float, coin: float) -> None:
        """Save the balance at this moment, at most once every 5 minutes."""
        last = self.db.execute("SELECT MAX(ts) AS t FROM snapshots").fetchone()["t"]
        if last is not None and ts - last < 300:
            return
        self.db.execute(
            "INSERT OR REPLACE INTO snapshots(ts, price, usdt, coin, value) VALUES(?, ?, ?, ?, ?)",
            (ts, price, usdt, coin, usdt + coin * price),
        )
        self._commit()

    def snapshots(self, limit: int = 2000) -> list:
        """Balance history, oldest first (the newest `limit` points)."""
        rows = self.db.execute(
            "SELECT * FROM (SELECT * FROM snapshots ORDER BY ts DESC LIMIT ?) ORDER BY ts", (limit,)
        )
        return [dict(r) for r in rows]

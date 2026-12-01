"""Saving and loading data. Everything goes into one SQLite file (a database in a single file).

Tables: prices (every price seen), trades (every paper trade), equity (account value over time),
events (messages shown on the dashboard), state (kill switch and other saved settings).
Money is stored as text so no rounding creeps in. Times are in UTC.
The trades table is the source of truth: the balance is always recalculated from it.
"""

from __future__ import annotations

import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path
from typing import Any

from .portfolio import Fill, Portfolio, Side

SCHEMA = """
CREATE TABLE IF NOT EXISTS prices (
    id INTEGER PRIMARY KEY,
    ts TEXT NOT NULL,
    price TEXT NOT NULL,
    source TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_prices_ts ON prices(ts);

CREATE TABLE IF NOT EXISTS trades (
    id INTEGER PRIMARY KEY,
    ts TEXT NOT NULL,
    mode TEXT NOT NULL CHECK (mode IN ('paper')),
    side TEXT NOT NULL CHECK (side IN ('buy', 'sell')),
    qty TEXT NOT NULL,
    price TEXT NOT NULL,
    mid TEXT NOT NULL,
    notional TEXT NOT NULL,
    fee_usd TEXT NOT NULL,
    realized_pnl TEXT NOT NULL,
    reason TEXT NOT NULL,
    source TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_trades_ts ON trades(ts);

CREATE TABLE IF NOT EXISTS equity (
    id INTEGER PRIMARY KEY,
    ts TEXT NOT NULL,
    equity TEXT NOT NULL,
    cash TEXT NOT NULL,
    qty TEXT NOT NULL,
    mark TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_equity_ts ON equity(ts);

CREATE TABLE IF NOT EXISTS events (
    id INTEGER PRIMARY KEY,
    ts TEXT NOT NULL,
    level TEXT NOT NULL,
    message TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS state (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL,
    updated_ts TEXT NOT NULL
);
"""


def iso(ts: datetime | None = None) -> str:
    """Current time (or `ts`) as text like 2026-11-30T14:00:00+00:00, always in UTC."""
    return (ts or datetime.now(timezone.utc)).astimezone(timezone.utc).isoformat(timespec="seconds")


class Database:
    """The bot's notebook: a SQLite file (data/....sqlite3) holding prices, trades, values and messages.

    You can open it with any SQLite viewer (e.g. 'DB Browser for SQLite') to look around.
    """

    def __init__(self, path: Path | str) -> None:
        """Open (or create) the database file and make sure all tables exist."""
        self.path = Path(path)
        if str(self.path) != ":memory:":
            self.path.parent.mkdir(parents=True, exist_ok=True)
        self.conn = sqlite3.connect(str(self.path), timeout=10, check_same_thread=False)
        self.conn.row_factory = sqlite3.Row
        self.conn.execute("PRAGMA journal_mode=WAL")
        self.conn.execute("PRAGMA busy_timeout=10000")
        self.conn.executescript(SCHEMA)
        self.conn.commit()

    def close(self) -> None:
        """Close the database file."""
        self.conn.close()

    @contextmanager
    def tx(self) -> Iterator[sqlite3.Connection]:
        """Group several writes so they all save together, or none do if something fails."""
        try:
            yield self.conn
            self.conn.commit()
        except Exception:
            self.conn.rollback()
            raise

    # --- state -------------------------------------------------------------
    def get_state(self, key: str, default: str | None = None) -> str | None:
        """Read one saved setting (like the kill switch) by name; returns `default` if not set."""
        row = self.conn.execute("SELECT value FROM state WHERE key = ?", (key,)).fetchone()
        return row["value"] if row else default

    def set_state(self, key: str, value: str) -> None:
        """Save one setting (like the kill switch) by name."""
        with self.tx() as c:
            c.execute(
                "INSERT INTO state(key, value, updated_ts) VALUES (?, ?, ?) "
                "ON CONFLICT(key) DO UPDATE SET value = excluded.value, updated_ts = excluded.updated_ts",
                (key, value, iso()),
            )

    def kill_switch_on(self) -> bool:
        """True if the kill switch is on (the bot must not trade)."""
        return self.get_state("kill_switch", "off") == "on"

    def set_kill_switch(self, on: bool, reason: str) -> None:
        """Turn the kill switch on or off and note the reason in the Events table."""
        self.set_state("kill_switch", "on" if on else "off")
        self.set_state("kill_reason", reason[:500])
        self.log("warn" if on else "info", f"kill switch {'ON' if on else 'off'}: {reason[:500]}")

    def starting_cash(self, default: Decimal) -> Decimal:
        """The starting cash is fixed on first run so later .env edits cannot rewrite history."""
        stored = self.get_state("starting_cash")
        if stored is None:
            self.set_state("starting_cash", str(default))
            return default
        return Decimal(stored)

    # --- writes ------------------------------------------------------------
    def log(self, level: str, message: str) -> None:
        """Add a message to the Events table (shown at the bottom of the dashboard)."""
        with self.tx() as c:
            c.execute("INSERT INTO events(ts, level, message) VALUES (?, ?, ?)", (iso(), level, message[:2000]))

    def insert_price(self, ts: datetime, price: Decimal, source: str) -> None:
        """Save one price we received."""
        with self.tx() as c:
            c.execute("INSERT INTO prices(ts, price, source) VALUES (?, ?, ?)", (iso(ts), str(price), source))

    def record_trade_and_equity(
        self, ts: datetime, fill: Fill, realized: Decimal, reason: str, source: str, pf: Portfolio, mark: Decimal
    ) -> None:
        """Trade and the equity snapshot after it are written in one transaction."""
        with self.tx() as c:
            c.execute(
                "INSERT INTO trades(ts, mode, side, qty, price, mid, notional, fee_usd, realized_pnl, reason, source) "
                "VALUES (?, 'paper', ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    iso(ts),
                    fill.side.value,
                    str(fill.qty),
                    str(fill.price),
                    str(fill.mid),
                    str(fill.notional),
                    str(fill.fee_usd),
                    str(realized),
                    reason,
                    source,
                ),
            )
            self._insert_equity(c, ts, pf, mark)

    def insert_equity(self, ts: datetime, pf: Portfolio, mark: Decimal) -> None:
        """Save a snapshot of the account value (used for the equity chart)."""
        with self.tx() as c:
            self._insert_equity(c, ts, pf, mark)

    @staticmethod
    def _insert_equity(c: sqlite3.Connection, ts: datetime, pf: Portfolio, mark: Decimal) -> None:
        """Helper that writes one account-value snapshot row."""
        c.execute(
            "INSERT INTO equity(ts, equity, cash, qty, mark) VALUES (?, ?, ?, ?, ?)",
            (iso(ts), str(pf.equity(mark)), str(pf.cash), str(pf.qty), str(mark)),
        )

    # --- reads -------------------------------------------------------------
    def replay_portfolio(self, starting_cash: Decimal) -> Portfolio:
        """Rebuild the paper account by replaying every saved trade from the start.

        This is why the trades table is 'the source of truth': balances are always recalculated from it.
        """
        pf = Portfolio(starting_cash=starting_cash)
        for r in self.conn.execute("SELECT side, qty, price, mid, fee_usd FROM trades ORDER BY id"):
            pf.apply(
                Fill(
                    side=Side(r["side"]),
                    qty=Decimal(r["qty"]),
                    price=Decimal(r["price"]),
                    mid=Decimal(r["mid"]),
                    fee_usd=Decimal(r["fee_usd"]),
                )
            )
        return pf

    def recent_prices(self, limit: int) -> list[sqlite3.Row]:
        """The last `limit` saved prices, oldest first."""
        rows = self.conn.execute("SELECT ts, price, source FROM prices ORDER BY id DESC LIMIT ?", (limit,)).fetchall()
        return list(reversed(rows))

    def last_price(self) -> sqlite3.Row | None:
        """The most recent saved price, or None if there are none yet."""
        return self.conn.execute("SELECT ts, price, source FROM prices ORDER BY id DESC LIMIT 1").fetchone()

    def equity_at_or_before(self, ts_iso: str) -> Decimal | None:
        """Account value at a given time (the last snapshot before it), or None."""
        row = self.conn.execute(
            "SELECT equity FROM equity WHERE ts <= ? ORDER BY id DESC LIMIT 1", (ts_iso,)
        ).fetchone()
        return Decimal(row["equity"]) if row else None

    def query(self, sql: str, params: tuple[Any, ...] = ()) -> list[dict[str, Any]]:
        """Run a read-only SQL query and return the rows as dictionaries (used by the dashboard)."""
        return [dict(r) for r in self.conn.execute(sql, params).fetchall()]

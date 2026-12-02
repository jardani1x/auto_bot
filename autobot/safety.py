"""Safety rules checked before EVERY order, in every mode.

If any rule says no, the order is not sent and the reason is written to the
log and shown on the dashboard. You can stop all trading at any time by
creating an empty file called STOP in the project folder.
"""

from __future__ import annotations

import time
from pathlib import Path

from .config import PROJECT_DIR

# A price that jumps more than this between two checks is treated as suspicious.
MAX_JUMP_PCT = 15.0
# How many checks in a row a big jump must hold before we believe it.
JUMP_CONFIRMATIONS = 3
# A price older than this (seconds) is treated as stale.
MAX_PRICE_AGE_SECONDS = 300


def start_of_today_utc(now: float) -> float:
    """Midnight (UTC) at the start of the day that contains `now`."""
    return now - (now % 86400)


class Safety:
    """Checks prices and orders against your limits."""

    def __init__(self, store, settings, stop_file: Path | None = None):
        """Keep the store and settings; `stop_file` can be changed in tests."""
        self.store = store
        self.settings = settings
        self.stop_file = stop_file or (PROJECT_DIR / "STOP")

    def stop_requested(self) -> bool:
        """True when the STOP file exists (the manual emergency brake)."""
        return self.stop_file.exists()

    def price_problem(self, price: float, price_ts: float, now: float) -> str:
        """Return why this price should not be traded on, or '' if it looks fine."""
        if price <= 0:
            return f"OKX sent a price of {price}, which cannot be right."
        age = now - price_ts
        if age > MAX_PRICE_AGE_SECONDS:
            return (
                f"The price is {age / 60:.0f} minutes old. Either OKX is having problems or this "
                "computer's clock is wrong (turn on automatic time)."
            )
        last = self.store.get("last_good_price")
        if last:
            jump = abs(price / last - 1) * 100
            if jump > MAX_JUMP_PCT:
                seen = self.store.get("jump_count", 0) + 1
                self.store.set("jump_count", seen)
                if seen < JUMP_CONFIRMATIONS:
                    return (
                        f"Price jumped {jump:.1f}% since the last check ({last:,.2f} -> {price:,.2f}). "
                        f"Waiting to see it {JUMP_CONFIRMATIONS - seen} more time(s) before trading."
                    )
        self.store.set("jump_count", 0)
        self.store.set("last_good_price", price)
        return ""

    def order_problem(self, action: dict, cash_usdt: float, now: float | None = None) -> str:
        """Return why this order must not be sent, or '' if it is allowed."""
        now = now if now is not None else time.time()
        s = self.settings
        if self.stop_requested():
            return "STOP file found in the project folder. Delete it to allow trading again."
        if action["side"] == "sell":
            return ""  # Selling only ever reduces risk, so the spending limits do not apply.

        usdt = action["usdt"]
        if usdt > s.max_order_usdt:
            return f"Order of {usdt:g} USDT is above MAX_ORDER_USDT ({s.max_order_usdt:g})."
        spent_today = self.store.spent_since(start_of_today_utc(now))
        if spent_today + usdt > s.max_daily_spend_usdt + 1e-9:
            return (
                f"Would bring today's spending to {spent_today + usdt:.2f} USDT, above "
                f"MAX_DAILY_SPEND_USDT ({s.max_daily_spend_usdt:g}). Resets at 00:00 UTC."
            )
        invested = self.store.get("position_cost", 0.0)
        if invested + usdt > s.max_total_invested_usdt + 1e-9:
            return (
                f"Would bring the money tied up in coins to {invested + usdt:.2f} USDT, above "
                f"MAX_TOTAL_INVESTED_USDT ({s.max_total_invested_usdt:g})."
            )
        if usdt > cash_usdt + 1e-9:
            return f"Not enough USDT: need {usdt:.2f}, have {cash_usdt:.2f}."
        return ""

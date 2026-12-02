"""The two trading plans. Neither one tries to guess where the price goes next.

Each strategy has three jobs:
  plan(price, now)        -> list of actions it wants (buy/sell), maybe empty
  after(action, outcome)  -> told how each action went: "filled", "blocked" or "failed"
  describe(price, now)    -> plain facts for the dashboard

An action is a small dictionary, e.g.
  {"side": "buy", "usdt": 10.0, "reason": "DCA: scheduled buy"}
  {"side": "sell", "qty": 0.0003, "reason": "Grid: sold 1 line up", "line": 61234.5}
"""

from __future__ import annotations

import time


class DcaStrategy:
    """Dollar-cost averaging: buy the same USDT amount every N hours. It never sells.

    Why: it removes timing decisions and keeps fees tiny. It does NOT beat the
    market; your result follows the coin's price.
    """

    name = "dca"

    def __init__(self, store, settings):
        """Remember where saved values live and the chosen amount and schedule."""
        self.store = store
        self.settings = settings

    def next_buy_at(self) -> float:
        """When the next scheduled buy is due (0 = right away)."""
        return float(self.store.get("dca_next_buy_at", 0))

    def plan(self, price: float, now: float) -> list:
        """Ask for one buy when the timer is due, otherwise nothing."""
        if now < self.next_buy_at():
            return []
        return [
            {
                "side": "buy",
                "usdt": self.settings.dca_usdt,
                "reason": f"DCA: scheduled buy (every {self.settings.dca_every_hours:g} h)",
            }
        ]

    def after(self, action: dict, outcome: str, fill: dict | None = None, now: float | None = None):
        """Move the timer forward after a buy, or after a buy the safety rules blocked.

        A "failed" buy (e.g. internet down) keeps the timer, so it is retried next check.
        """
        if outcome in ("filled", "blocked"):
            now = now if now is not None else time.time()
            self.store.set("dca_next_buy_at", now + self.settings.dca_every_hours * 3600)

    def describe(self, price: float, now: float) -> dict:
        """Facts for the dashboard: amount, schedule and when the next buy happens."""
        due = self.next_buy_at()
        return {
            "name": "DCA (buy on a schedule)",
            "summary": f"Buys {self.settings.dca_usdt:g} {self.settings.quote_coin} of "
            f"{self.settings.base_coin} every {self.settings.dca_every_hours:g} hours. Never sells.",
            "next_buy_at": due if due > now else now,
        }


class GridStrategy:
    """Grid: price lines between GRID_LOW and GRID_HIGH.

    Each time the price falls through a line, buy one slice. When the price later
    rises to the next line up, sell that slice. Each round trip earns the gap
    between lines minus fees.

    Honest warning: grids show a high "win rate" because each slice only sells
    at a profit. If the price falls below the range and stays there, the slices
    are stuck and you hold coins at a loss. GRID_STOP_BELOW can sell everything
    if that happens.
    """

    name = "grid"

    def __init__(self, store, settings):
        """Remember where saved values live and work out the grid lines."""
        self.store = store
        self.settings = settings
        self.lines = settings.grid_lines()
        self._reset_if_range_changed()

    # ----- saved state helpers -----

    def lots(self) -> dict:
        """Open slices, keyed by the buy line. Each: {buy_line, target, qty, cost}."""
        return self.store.get("grid_lots", {})

    def _save_lots(self, lots: dict) -> None:
        """Save the open slices."""
        self.store.set("grid_lots", lots)

    @staticmethod
    def _key(line: float) -> str:
        """A stable text key for a line price."""
        return f"{line:.8g}"

    def _reset_if_range_changed(self) -> None:
        """If you changed the grid settings, start watching fresh (open slices are kept)."""
        fingerprint = [self.settings.grid_low, self.settings.grid_high, self.settings.grid_levels]
        if self.store.get("grid_fingerprint") != fingerprint:
            self.store.set("grid_fingerprint", fingerprint)
            self.store.set("grid_last_price", None)
            self.store.set("grid_stopped", False)

    # ----- the three strategy jobs -----

    def plan(self, price: float, now: float) -> list:
        """Work out which slices to buy or sell at this price."""
        actions = []
        lots = self.lots()
        stop = self.settings.grid_stop_below

        # 1) Emergency exit: price fell under GRID_STOP_BELOW -> sell every slice, then pause.
        #    Keeps asking to sell each check until every slice is gone (in case a sell fails).
        if (stop and price < stop) or self.store.get("grid_stopped"):
            if not self.store.get("grid_stopped"):
                self.store.set("grid_stopped", True)
                self.store.log(
                    f"Grid stop: price {price:,.2f} fell under {stop:,.2f}. Selling every slice; "
                    "no new buys until you set a new range.",
                    "warn",
                )
            for lot in lots.values():
                actions.append(
                    {
                        "side": "sell",
                        "qty": lot["qty"],
                        "line": lot["buy_line"],
                        "reason": "Grid: STOP - selling everything (GRID_STOP_BELOW)",
                    }
                )
            return actions

        # 2) Sell any slice whose target line has been reached.
        for lot in lots.values():
            if price >= lot["target"]:
                actions.append(
                    {
                        "side": "sell",
                        "qty": lot["qty"],
                        "line": lot["buy_line"],
                        "reason": f"Grid: sold slice bought at line {lot['buy_line']:,.2f}",
                    }
                )

        # 3) Buy one slice for each line the price fell through since the last check.
        #    The top line has no line above it to sell at, so it never buys.
        last = self.store.get("grid_last_price")
        if last is not None:
            for i, line in enumerate(self.lines[:-1]):
                if last > line >= price and self._key(line) not in lots:
                    actions.append(
                        {
                            "side": "buy",
                            "usdt": self.settings.grid_order_usdt,
                            "line": line,
                            "target": self.lines[i + 1],
                            "reason": f"Grid: price fell through line {line:,.2f}",
                        }
                    )
        self.store.set("grid_last_price", price)
        return actions

    def after(self, action: dict, outcome: str, fill: dict | None = None, now: float | None = None):
        """Update the open slices once we know how an action went."""
        lots = self.lots()
        key = self._key(action["line"])
        if action["side"] == "buy":
            if outcome == "filled" and fill:
                lots[key] = {
                    "buy_line": action["line"],
                    "target": action["target"],
                    "qty": fill["qty"],
                    "cost": fill["usdt"],
                }
            elif outcome == "failed":
                # Pretend we were still above this line, so the buy is retried next check.
                last = self.store.get("grid_last_price") or 0
                self.store.set("grid_last_price", max(last, action["line"] * 1.000001))
        elif action["side"] == "sell" and outcome == "filled":
            lots.pop(key, None)
        self._save_lots(lots)

    def describe(self, price: float, now: float) -> dict:
        """Facts for the dashboard: the lines, which ones hold a slice, and warnings."""
        lots = self.lots()
        s = self.settings
        warning = ""
        if self.store.get("grid_stopped"):
            warning = "Stopped by GRID_STOP_BELOW. Set a new range to restart."
        elif self.lines and price < self.lines[0]:
            warning = "Price is BELOW the grid. No new buys; open slices wait for price to return."
        elif self.lines and price > self.lines[-1]:
            warning = "Price is ABOVE the grid. Nothing to buy until it comes back down."
        return {
            "name": "Grid (buy dips, sell rises)",
            "summary": f"{len(self.lines)} lines from {s.grid_low:,.2f} to {s.grid_high:,.2f}, "
            f"{s.grid_step_pct():.2f}% apart. Each slice is {s.grid_order_usdt:g} {s.quote_coin}. "
            f"Profit per round trip about "
            f"{s.grid_order_usdt * (s.grid_step_pct() - s.round_trip_cost_pct) / 100:.2f} "
            f"{s.quote_coin} after fees.",
            "lines": [
                {"price": line, "holding": self._key(line) in lots} for line in self.lines
            ],
            "warning": warning,
        }


def make_strategy(store, settings):
    """Pick the strategy named in STRATEGY."""
    return GridStrategy(store, settings) if settings.strategy == "grid" else DcaStrategy(store, settings)

"""The trading plans ("strategies"). Pick one with STRATEGY= in your .env file.

  ma_cross  buy when a fast moving average crosses above a slow one, sell when it
            crosses back below (a basic "signal" bot)
  dca       buy a fixed amount on a schedule, never sells
  grid      buy a slice each time price falls to a line, sell it one line higher

Each strategy has three jobs:
  plan(price, now, candles) -> list of actions it wants (buy/sell), maybe empty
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

    def plan(self, price: float, now: float, candles: list | None = None) -> list:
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

    def plan(self, price: float, now: float, candles: list | None = None) -> list:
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


def sma(values: list, period: int) -> float | None:
    """Simple moving average: the average of the last `period` values (None if too few)."""
    if period <= 0 or len(values) < period:
        return None
    return sum(values[-period:]) / period


def sma_line(candles: list, period: int) -> list:
    """The moving average at every candle, as chart points [{time, value}]."""
    points, running = [], 0.0
    for i, candle in enumerate(candles):
        running += candle["close"]
        if i >= period:
            running -= candles[i - period]["close"]
        if i >= period - 1:
            points.append({"time": candle["time"], "value": running / period})
    return points


class MaCrossStrategy:
    """Moving-average crossover: a basic signal bot.

    On every finished candle it compares two averages of the closing price:
      * fast (e.g. last 20 candles) reacts quickly
      * slow (e.g. last 50 candles) reacts slowly
    Fast crosses ABOVE slow -> buy MA_TRADE_USDT.
    Fast crosses BELOW slow -> sell what this strategy bought.

    Honest warning: in sideways markets the averages cross back and forth often,
    and each round trip pays fees twice. A rule this simple usually does not beat
    just holding. Watch the "If you had just bought and held" card.
    """

    name = "ma_cross"

    def __init__(self, store, settings):
        """Remember where saved values live and the chosen average lengths."""
        self.store = store
        self.settings = settings

    def holding(self) -> bool:
        """True while this strategy owns coins from a buy signal."""
        return bool(self.store.get("ma_holding", False))

    def plan(self, price: float, now: float, candles: list | None = None) -> list:
        """Look at the newest FINISHED candle once, and buy or sell if the averages crossed."""
        s = self.settings
        closed = [c for c in (candles or []) if c["closed"]]
        if len(closed) < s.ma_slow + 1:
            return []  # not enough history yet (or the candle download failed)
        newest = closed[-1]["time"]
        if self.store.get("ma_last_candle") == newest:
            return []  # this candle was already checked
        self.store.set("ma_last_candle", newest)

        closes = [c["close"] for c in closed]
        fast_now, slow_now = sma(closes, s.ma_fast), sma(closes, s.ma_slow)
        fast_before, slow_before = sma(closes[:-1], s.ma_fast), sma(closes[:-1], s.ma_slow)
        crossed_up = fast_before <= slow_before and fast_now > slow_now
        crossed_down = fast_before >= slow_before and fast_now < slow_now

        if crossed_up and not self.holding():
            return [
                {
                    "side": "buy",
                    "usdt": s.ma_trade_usdt,
                    "reason": f"MA cross: MA{s.ma_fast} crossed above MA{s.ma_slow}",
                }
            ]
        if crossed_down and self.holding():
            return [
                {
                    "side": "sell",
                    "qty": self.store.get("ma_qty", 0.0),
                    "reason": f"MA cross: MA{s.ma_fast} crossed below MA{s.ma_slow}",
                }
            ]
        return []

    def after(self, action: dict, outcome: str, fill: dict | None = None, now: float | None = None):
        """Remember whether we now hold coins; retry the same candle if the order failed."""
        if outcome == "filled" and fill:
            if action["side"] == "buy":
                self.store.set("ma_holding", True)
                self.store.set("ma_qty", self.store.get("ma_qty", 0.0) + fill["qty"])
            else:
                left = max(0.0, self.store.get("ma_qty", 0.0) - fill["qty"])
                # Tiny leftovers (below OKX's minimum size) count as sold.
                self.store.set("ma_qty", left)
                self.store.set("ma_holding", left * fill["price"] >= 1.0)
        elif outcome == "failed":
            self.store.set("ma_last_candle", None)  # check this candle again next time
        elif outcome == "blocked" and action["side"] == "sell":
            # Nothing left to sell (e.g. coins were sold by hand), so stop waiting to sell.
            self.store.set("ma_holding", False)
            self.store.set("ma_qty", 0.0)

    def describe(self, price: float, now: float) -> dict:
        """Facts for the dashboard: the two averages, the trend, and what happens next."""
        s = self.settings
        # Finished candles only, so the lines on the chart match what the signal uses.
        candles = [c for c in (self.store.get("candles", []) or []) if c["closed"]]
        closes = [c["close"] for c in candles]
        fast, slow = sma(closes, s.ma_fast), sma(closes, s.ma_slow)
        if fast is None or slow is None:
            status = f"Collecting price history (needs {s.ma_slow + 1} finished candles)."
        elif self.holding():
            status = (f"Holding. Will SELL when MA{s.ma_fast} ({fast:,.2f}) crosses below "
                      f"MA{s.ma_slow} ({slow:,.2f}).")
        else:
            status = (f"Waiting. Will BUY when MA{s.ma_fast} ({fast:,.2f}) crosses above "
                      f"MA{s.ma_slow} ({slow:,.2f}).")
        return {
            "name": f"MA cross ({s.ma_fast}/{s.ma_slow}, {s.candle_bar} candles)",
            "summary": f"Buys {s.ma_trade_usdt:g} {s.quote_coin} when the {s.ma_fast}-candle average "
            f"crosses above the {s.ma_slow}-candle average; sells when it crosses back below. "
            "Only finished candles count.",
            "status": status,
            "overlays": [
                {"name": f"MA{s.ma_fast}", "color": "#f0b90b", "points": sma_line(candles, s.ma_fast)},
                {"name": f"MA{s.ma_slow}", "color": "#3d8bfd", "points": sma_line(candles, s.ma_slow)},
            ],
        }


# To add your own strategy later: write a class with plan / after / describe
# (copy MaCrossStrategy as a starting point), add it here, and to VALID_STRATEGIES
# in config.py. Then set STRATEGY=<its name> in .env.
STRATEGIES = {"ma_cross": MaCrossStrategy, "dca": DcaStrategy, "grid": GridStrategy}


def make_strategy(store, settings):
    """Create the strategy named in STRATEGY."""
    return STRATEGIES[settings.strategy](store, settings)

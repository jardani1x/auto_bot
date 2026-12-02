"""The main loop: check the price, ask the strategy, check safety, trade, record.

One "check" (a tick) happens every CHECK_EVERY_SECONDS. Problems such as the
internet dropping are logged and retried; they never crash the bot.
"""

from __future__ import annotations

import time

from .broker import make_broker
from .okx import OkxClient, OkxError, OrderStatusUnknown
from .safety import Safety
from .strategies import make_strategy


class Bot:
    """Ties everything together. Create one, then call `run_forever()`."""

    def __init__(self, settings, store, prices=None, broker=None, safety=None):
        """Build the bot. Tests can pass in fake `prices`, `broker` and `safety`."""
        self.settings = settings
        self.store = store
        self.prices = prices or OkxClient(demo=(settings.mode == "demo"))
        self.broker = broker or make_broker(store, settings)
        self.safety = safety or Safety(store, settings)
        self.strategy = make_strategy(store, settings)
        self.running = True

    # ----- bookkeeping of the coins this bot owns -----

    def _record_buy(self, fill: dict) -> None:
        """Add a buy to the bot's own position (coins held and what they cost)."""
        self.store.set("position_qty", self.store.get("position_qty", 0.0) + fill["qty"])
        self.store.set("position_cost", self.store.get("position_cost", 0.0) + fill["usdt"])

    def _record_sell(self, fill: dict) -> float:
        """Remove sold coins from the position and return the profit/loss locked in."""
        qty_held = self.store.get("position_qty", 0.0)
        cost_held = self.store.get("position_cost", 0.0)
        share = min(1.0, fill["qty"] / qty_held) if qty_held > 0 else 1.0
        cost_removed = cost_held * share
        self.store.set("position_qty", max(0.0, qty_held - fill["qty"]))
        self.store.set("position_cost", max(0.0, cost_held - cost_removed))
        return (fill["usdt"] - fill["fee_usdt"]) - cost_removed

    # ----- one check -----

    def tick(self, now: float | None = None) -> None:
        """Do one full check. Safe to call repeatedly."""
        now = now if now is not None else time.time()
        s = self.settings
        try:
            quote = self.prices.ticker(s.symbol)
        except OkxError as exc:
            self.store.log(f"Could not get the price: {exc}", "warn")
            return
        price = quote["price"]
        self.store.set("last_price", price)
        self.store.set("last_check_at", now)
        if self.store.get("first_price") is None:
            # Remembered once, so the dashboard can compare with "just buying and holding".
            self.store.set("first_price", price)

        problem = self.safety.price_problem(price, quote["ts"], now)
        if problem:
            self.store.log(f"Not trading this check: {problem}", "warn")
            return

        for action in self.strategy.plan(price, now):
            self._do(action, price, now)

        try:
            balances = self.broker.balances()
            self.store.add_snapshot(now, price, balances["usdt"], balances["coin"])
        except OkxError as exc:
            self.store.log(f"Could not read balances: {exc}", "warn")

    def _do(self, action: dict, price: float, now: float) -> None:
        """Check one action against the safety rules, then carry it out and record it."""
        s = self.settings
        if action["side"] == "sell":
            # Never sell more than this bot bought (protects coins you already owned).
            action["qty"] = min(action["qty"], self.store.get("position_qty", 0.0))
            if action["qty"] <= 0:
                self.strategy.after(action, "blocked", None, now)
                return
        try:
            cash = self.broker.balances()["usdt"] if action["side"] == "buy" else 0.0
        except OkxError as exc:
            self.store.log(f"Could not check balance before trading: {exc}", "warn")
            self.strategy.after(action, "failed", None, now)
            return

        problem = self.safety.order_problem(action, cash, now)
        if problem:
            self.store.log(f"Blocked {action['side']}: {problem}", "warn")
            self.strategy.after(action, "blocked", None, now)
            return

        try:
            if action["side"] == "buy":
                fill = self.broker.buy(action["usdt"], price)
            else:
                fill = self.broker.sell(action["qty"], price)
        except OrderStatusUnknown as exc:
            self.store.log(str(exc), "error")
            self.strategy.after(action, "blocked", None, now)
            return
        except OkxError as exc:
            if exc.code:
                # OKX clearly said no (e.g. order too small, not enough balance). Retrying the
                # same order every minute would only repeat the error, so skip this one.
                self.store.log(f"OKX refused the {action['side']}, skipping it: {exc}", "error")
                self.strategy.after(action, "blocked", None, now)
            else:
                # No answer (internet problem): nothing happened, so try again next check.
                self.store.log(f"{action['side'].capitalize()} failed, will retry: {exc}", "error")
                self.strategy.after(action, "failed", None, now)
            return
        if fill is None:
            self.strategy.after(action, "blocked", None, now)
            return

        realized = None
        if action["side"] == "buy":
            self._record_buy(fill)
        else:
            realized = self._record_sell(fill)
        self.store.add_trade(
            {
                "ts": now,
                "side": action["side"],
                "symbol": s.symbol,
                "qty": fill["qty"],
                "price": fill["price"],
                "usdt": fill["usdt"],
                "fee_usdt": fill["fee_usdt"],
                "reason": action["reason"],
                "realized_pnl": realized,
                "order_id": fill.get("order_id", ""),
            }
        )
        self.strategy.after(action, "filled", fill, now)
        pnl = f", profit {realized:+.2f} USDT" if realized is not None else ""
        self.store.log(
            f"{action['side'].upper()} {fill['qty']:.8g} {s.base_coin} at {fill['price']:,.2f} "
            f"({fill['usdt']:.2f} USDT, fee {fill['fee_usdt']:.4f}){pnl}. {action['reason']}"
        )

    # ----- run until stopped -----

    def run_forever(self, sleep=time.sleep) -> None:
        """Check every CHECK_EVERY_SECONDS until Ctrl+C is pressed."""
        s = self.settings
        self.store.log(
            f"Bot started: MODE={s.mode}, {s.symbol}, STRATEGY={s.strategy}, "
            f"checking every {s.check_every_seconds} s. Press Ctrl+C to stop."
        )
        while self.running:
            started = time.time()
            try:
                self.tick()
            except Exception as exc:  # noqa: BLE001 - keep running whatever happens
                self.store.log(f"Unexpected problem (bot keeps running): {exc!r}", "error")
            wait = max(1.0, s.check_every_seconds - (time.time() - started))
            sleep(wait)

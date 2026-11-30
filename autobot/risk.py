"""Risk limits. Every order passes through here before the broker sees it.

These are written to carry over unchanged to a future real bot wallet:
- per-trade cap (MAX_TRADE_USD)
- max position (MAX_POSITION_USD)
- daily loss limit (DAILY_LOSS_LIMIT_USD) which trips the kill switch
- kill switch (persisted in the database, set from the dashboard or CLI, only a human clears it)
"""

from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal

from .config import Settings
from .portfolio import QTY_STEP, ZERO, Portfolio, Side
from .strategy import Target


@dataclass(frozen=True)
class Order:
    """A trade the bot wants to make: buy or sell, how much, and why."""

    side: Side
    qty: Decimal  # base token
    reason: str


@dataclass(frozen=True)
class RiskDecision:
    """The risk manager's answer: an approved order (or None) and a short note explaining why."""

    order: Order | None
    note: str  # why we did or did not trade; shown on the dashboard
    trip_kill_switch: bool = False


def _round_down(qty: Decimal) -> Decimal:
    """Round an amount down to 12 decimals so we never try to trade more than we have."""
    return qty.quantize(QTY_STEP, rounding="ROUND_DOWN")


class RiskManager:
    """The safety officer. Every order passes through `decide()` before anything happens."""

    def __init__(self, settings: Settings) -> None:
        """Remember the limits from the settings."""
        self.s = settings

    def _est_fee(self, notional: Decimal) -> Decimal:
        """Estimate the fee for a trade of `notional` dollars."""
        return notional * self.s.trade_fee_rate + self.s.fixed_fee_usd

    def decide(
        self,
        target: Target | None,
        pf: Portfolio,
        mid: Decimal,
        day_pnl: Decimal,
        kill_switch_on: bool,
    ) -> RiskDecision:
        """Turn the strategy's wish (be long / be flat) into a safe order, or say no.

        Checks, in order: kill switch, daily loss limit, per-trade cap, max position, enough cash.
        """
        s = self.s
        if kill_switch_on:
            return RiskDecision(None, "kill switch is on; no trading")
        if day_pnl <= -s.daily_loss_limit_usd:
            return RiskDecision(
                None,
                f"daily loss {day_pnl:.2f} hit limit -{s.daily_loss_limit_usd}; kill switch tripped",
                trip_kill_switch=True,
            )
        if target is None:
            return RiskDecision(None, "strategy warming up")
        if mid <= 0:
            return RiskDecision(None, "no valid price")

        position_usd = pf.position_value(mid)

        if target is Target.LONG:
            goal = min(s.target_position_usd, s.max_position_usd)
            gap = goal - position_usd
            if gap < s.min_trade_usd:
                return RiskDecision(None, "at target position")
            buy_px = mid * (1 + s.slippage_rate)
            notional = min(gap, s.max_trade_usd, s.max_position_usd - position_usd)
            # Leave room for fees in cash.
            affordable = (pf.cash - s.fixed_fee_usd) / (1 + s.trade_fee_rate)
            notional = min(notional, affordable)
            if notional < s.min_trade_usd:
                return RiskDecision(None, "not enough cash for a minimum-size buy")
            qty = _round_down(notional / buy_px)
            if qty <= 0:
                return RiskDecision(None, "buy size rounds to zero")
            return RiskDecision(Order(Side.BUY, qty, f"target long; gap {gap:.2f} USD"), "buy approved")

        # Target.FLAT
        if pf.qty <= ZERO:
            return RiskDecision(None, "flat")
        sell_px = mid * (1 - s.slippage_rate)
        max_qty_by_cap = _round_down(s.max_trade_usd / sell_px)
        qty = min(pf.qty, max_qty_by_cap)
        remaining_usd = (pf.qty - qty) * mid
        if remaining_usd < s.min_trade_usd:
            qty = pf.qty  # sell the tail too, so we do not leave an unsellable crumb
        if qty * mid < s.min_trade_usd and qty < pf.qty:
            return RiskDecision(None, "sell size below minimum")
        return RiskDecision(Order(Side.SELL, qty, "target flat"), "sell approved")

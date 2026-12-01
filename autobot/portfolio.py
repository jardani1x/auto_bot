"""The paper account: how much cash and how many coins we hold, and the profit/loss maths.

A check that always holds (and is tested):
    account value - starting cash = realized profit + unrealized profit - fees paid
"""

from __future__ import annotations

from dataclasses import dataclass, field
from decimal import Decimal
from enum import Enum

ZERO = Decimal(0)
QTY_STEP = Decimal("1e-12")  # base-token quantity precision we keep
DUST = Decimal("1e-10")  # quantities below this are treated as zero


class Side(str, Enum):
    """Buy or sell."""

    BUY = "buy"
    SELL = "sell"


@dataclass(frozen=True)
class Fill:
    """One completed (paper) trade: side, amount, price paid, the mid price, and fees."""

    side: Side
    qty: Decimal  # base token
    price: Decimal  # quote per base, after slippage
    mid: Decimal  # mid price the fill was based on
    fee_usd: Decimal  # pool fee + gas, in quote units

    @property
    def notional(self) -> Decimal:
        """Trade size in dollars: amount x price."""
        return self.qty * self.price


@dataclass
class Portfolio:
    """The paper account: cash, coins held, and profit/loss bookkeeping.

    Realized P&L = profit locked in by selling. Unrealized P&L = profit on coins you still hold.
    """

    starting_cash: Decimal
    cash: Decimal = field(init=False)  # starts equal to starting_cash
    qty: Decimal = ZERO
    cost_basis: Decimal = ZERO  # total quote spent on the base we still hold (excluding fees)
    realized_pnl: Decimal = ZERO  # before fees
    fees_paid: Decimal = ZERO
    trade_count: int = 0

    def __post_init__(self) -> None:
        """A new account starts with all of its starting cash and no coins."""
        self.cash = self.starting_cash

    @property
    def avg_entry(self) -> Decimal:
        """Average price paid for the coins currently held (0 if none)."""
        return self.cost_basis / self.qty if self.qty > 0 else ZERO

    def position_value(self, mark: Decimal) -> Decimal:
        """Dollar value of the coins held, at price `mark`."""
        return self.qty * mark

    def unrealized_pnl(self, mark: Decimal) -> Decimal:
        """Profit or loss on coins still held, if sold at price `mark` (before fees)."""
        return self.qty * mark - self.cost_basis

    def equity(self, mark: Decimal) -> Decimal:
        """Total account value: cash + coins held x price `mark`."""
        return self.cash + self.qty * mark

    def net_pnl(self, mark: Decimal) -> Decimal:
        """Total profit or loss since the start, after fees."""
        return self.equity(mark) - self.starting_cash

    def apply(self, fill: Fill) -> Decimal:
        """Apply a fill. Returns the realized P&L of this fill (before fees). Raises on an impossible fill."""
        if fill.qty <= 0 or fill.price <= 0 or fill.fee_usd < 0:
            raise ValueError(f"invalid fill {fill}")
        notional = fill.notional
        if fill.side is Side.BUY:
            if notional + fill.fee_usd > self.cash:
                raise ValueError("insufficient cash for buy")
            self.cash -= notional + fill.fee_usd
            self.cost_basis += notional
            self.qty += fill.qty
            realized = ZERO
        else:
            if fill.qty > self.qty:
                raise ValueError(f"cannot sell {fill.qty}, only {self.qty} held")
            avg = self.avg_entry
            released_cost = avg * fill.qty
            realized = notional - released_cost
            self.qty -= fill.qty
            self.cost_basis -= released_cost
            self.cash += notional - fill.fee_usd
            self.realized_pnl += realized
            if ZERO < self.qty < DUST:
                # Write off leftover dust: its cost becomes a realized loss, so the identity still holds.
                self.realized_pnl -= self.cost_basis
                realized -= self.cost_basis
                self.qty = ZERO
                self.cost_basis = ZERO
            elif self.qty == ZERO:
                self.cost_basis = ZERO
        self.fees_paid += fill.fee_usd
        self.trade_count += 1
        return realized

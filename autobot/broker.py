"""The "broker" is whoever carries out an approved order.

PaperBroker only pretends: it works out the price and fees and records the result. No money moves.
LiveBroker is an empty placeholder that refuses to run, so this code cannot place real orders.
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from decimal import Decimal

from .config import Settings
from .portfolio import Fill, Side
from .risk import Order


class Broker(ABC):
    """Anything that can carry out an approved order. Today only the paper (pretend) broker exists."""

    mode: str

    @abstractmethod
    def execute(self, order: Order, mid: Decimal) -> Fill:
        """Carry out `order` around the current mid price and return what happened (a Fill)."""


class PaperBroker(Broker):
    """Fills at mid +/- slippage, charges the pool fee on notional plus a flat gas estimate."""

    mode = "paper"

    def __init__(self, settings: Settings) -> None:
        """Remember the settings (fees, slippage) used to price pretend trades."""
        self.s = settings

    def execute(self, order: Order, mid: Decimal) -> Fill:
        """Pretend to trade: buy a little above the mid price, sell a little below, and charge fees."""
        if mid <= 0:
            raise ValueError("mid price must be positive")
        if order.side is Side.BUY:
            price = mid * (1 + self.s.slippage_rate)
        else:
            price = mid * (1 - self.s.slippage_rate)
        notional = order.qty * price
        fee = notional * self.s.trade_fee_rate + self.s.fixed_fee_usd
        return Fill(side=order.side, qty=order.qty, price=price, mid=mid, fee_usd=fee)


class LiveBroker(Broker):  # pragma: no cover - intentionally unusable
    """NOT IMPLEMENTED. Design notes for a later version:

    - A separate bot wallet holding only what you can afford to lose, never your main MetaMask.
    - Key loaded from an encrypted keystore (password via OS keyring or prompt), never from git or plain .env.
    - Every order still goes through RiskManager (per-trade cap, max position, daily loss, kill switch).
    - Quote with QuoterV2 first, set amountOutMinimum from the quote and SLIPPAGE_BPS, short deadline.
    - Simulate with eth_call before sending; wait for receipt; record the on-chain fill, not the quote.
    - Token approvals limited to the per-trade cap rather than unlimited.
    """

    mode = "live"

    def __init__(self, *_: object, **__: object) -> None:
        """Always refuses to start: real trading is switched off in this version on purpose."""
        raise NotImplementedError("Live trading is not implemented. This build is paper-only.")

    def execute(self, order: Order, mid: Decimal) -> Fill:
        """Never used. Real trading is not built yet."""
        raise NotImplementedError

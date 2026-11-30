"""Brokers turn an approved Order into a Fill.

PaperBroker simulates the fill. LiveBroker is a stub that documents the intended design and
refuses to run, so nothing in this codebase can move real funds.
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from decimal import Decimal

from .config import Settings
from .portfolio import Fill, Side
from .risk import Order


class Broker(ABC):
    mode: str

    @abstractmethod
    def execute(self, order: Order, mid: Decimal) -> Fill: ...


class PaperBroker(Broker):
    """Fills at mid +/- slippage, charges the pool fee on notional plus a flat gas estimate."""

    mode = "paper"

    def __init__(self, settings: Settings) -> None:
        self.s = settings

    def execute(self, order: Order, mid: Decimal) -> Fill:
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
        raise NotImplementedError("Live trading is not implemented. This build is paper-only.")

    def execute(self, order: Order, mid: Decimal) -> Fill:
        raise NotImplementedError

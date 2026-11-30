"""The bot's live strategy: decides whether we want to hold coins (LONG) or just cash (FLAT).

How much to buy or sell is NOT decided here; risk.py does that, within your limits.
The moving-average crossover below is a simple placeholder, not a money-maker. Use the strategy lab
(autobot/research) to test ideas before changing this.
"""

from __future__ import annotations

from collections import deque
from collections.abc import Iterable
from decimal import Decimal
from enum import Enum


class Target(str, Enum):
    """What the strategy wants: LONG (hold coins) or FLAT (hold only cash)."""

    LONG = "long"
    FLAT = "flat"


class SmaCrossStrategy:
    """Long when the fast simple moving average is above the slow one, flat otherwise."""

    name = "sma_cross"

    def __init__(self, fast: int, slow: int) -> None:
        """Set the two moving-average lengths, e.g. fast=5 and slow=20 prices."""
        if not 1 <= fast < slow:
            raise ValueError("need 1 <= fast < slow")
        self.fast = fast
        self.slow = slow
        self._prices: deque[Decimal] = deque(maxlen=slow)

    def warm_up(self, prices: Iterable[Decimal]) -> None:
        """Feed in saved prices after a restart so the averages are ready straight away."""
        for p in prices:
            self._prices.append(p)

    @property
    def ready(self) -> bool:
        """True once there are enough prices to compute the slow average."""
        return len(self._prices) >= self.slow

    def update(self, price: Decimal) -> Target | None:
        """Add a price; return the target, or None while warming up."""
        self._prices.append(price)
        if not self.ready:
            return None
        prices = list(self._prices)
        fast_avg = sum(prices[-self.fast :], Decimal(0)) / self.fast
        slow_avg = sum(prices, Decimal(0)) / self.slow
        return Target.LONG if fast_avg > slow_avg else Target.FLAT

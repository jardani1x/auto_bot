"""Strategy: decides a target (long or flat). Sizing and limits live elsewhere.

The SMA crossover here is a placeholder to exercise the plumbing. It is not expected to make money.
"""

from __future__ import annotations

from collections import deque
from collections.abc import Iterable
from decimal import Decimal
from enum import Enum


class Target(str, Enum):
    LONG = "long"
    FLAT = "flat"


class SmaCrossStrategy:
    """Long when the fast simple moving average is above the slow one, flat otherwise."""

    name = "sma_cross"

    def __init__(self, fast: int, slow: int) -> None:
        if not 1 <= fast < slow:
            raise ValueError("need 1 <= fast < slow")
        self.fast = fast
        self.slow = slow
        self._prices: deque[Decimal] = deque(maxlen=slow)

    def warm_up(self, prices: Iterable[Decimal]) -> None:
        for p in prices:
            self._prices.append(p)

    @property
    def ready(self) -> bool:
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

"""The bot's live strategy: decides whether we want to hold coins (LONG) or just cash (FLAT).

How much to buy or sell is NOT decided here; risk.py does that, within your limits.
Pick one with STRATEGY in your .env file:
- sma_cross (default): a simple placeholder, not a money-maker.
- calm_trend: the strategy lab's best near-miss. It has NOT passed the lab's luck check; it is here
  so you can watch it in paper mode, not because it is proven.
Use the strategy lab (autobot/research) to test ideas before changing this.
"""

from __future__ import annotations

from collections import deque
from collections.abc import Iterable
from datetime import datetime, timezone
from decimal import Decimal
from enum import Enum
from typing import Protocol

from .research.strategies import calm_trend


class Target(str, Enum):
    """What the strategy wants: LONG (hold coins) or FLAT (hold only cash)."""

    LONG = "long"
    FLAT = "flat"


class Strategy(Protocol):
    """The shape every live strategy follows: give it each new price, it answers LONG, FLAT or None."""

    name: str

    def update(self, price: Decimal, ts: datetime) -> Target | None:
        """Add a price seen at time `ts`; return the target, or None while warming up."""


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

    def update(self, price: Decimal, ts: datetime | None = None) -> Target | None:
        """Add a price; return the target, or None while warming up. (`ts` is not needed here.)"""
        self._prices.append(price)
        if not self.ready:
            return None
        prices = list(self._prices)
        fast_avg = sum(prices[-self.fast :], Decimal(0)) / self.fast
        slow_avg = sum(prices, Decimal(0)) / self.slow
        return Target.LONG if fast_avg > slow_avg else Target.FLAT


class CalmTrendStrategy:
    """Hourly trend follower that sits out choppy markets (the lab's `calm_trend`, unchanged).

    Hold coins when BOTH are true, judged on hourly closing prices:
    1. the price is higher than it was `lookback_hours` ago (an uptrend), and
    2. the path there was "clean": efficiency ratio >= `er_min` (see research/strategies.py).
    The bot sees a price every 30 seconds, so this class first turns those into hourly closes.
    The decision uses finished hours only, so it changes at most once an hour, like in the lab.
    """

    name = "calm_trend"

    def __init__(self, lookback_hours: int, er_min: float) -> None:
        """Set the lookback (e.g. 168 hours = 1 week) and the minimum efficiency ratio (e.g. 0.2)."""
        if lookback_hours < 2 or not 0 < er_min < 1:
            raise ValueError("need lookback_hours >= 2 and 0 < er_min < 1")
        self.lookback = lookback_hours
        self.er_min = er_min
        self._closes: deque[float] = deque(maxlen=lookback_hours + 1)
        self._hour: datetime | None = None  # start of the hour we are collecting prices for
        self._last: Decimal | None = None  # latest price seen in that hour

    def warm_up_closes(self, closes: Iterable[float]) -> None:
        """Load finished hourly closes (oldest first), e.g. from OKX history, so it can decide at once."""
        for c in closes:
            self._closes.append(float(c))

    @property
    def ready(self) -> bool:
        """True once there are enough hourly closes to look back `lookback_hours`."""
        return len(self._closes) > self.lookback

    def update(self, price: Decimal, ts: datetime) -> Target | None:
        """Add a price seen at time `ts`; return the target, or None while warming up."""
        hour = ts.astimezone(timezone.utc).replace(minute=0, second=0, microsecond=0)
        if self._hour is not None and hour > self._hour and self._last is not None:
            self._closes.append(float(self._last))  # the previous hour just finished
        if self._hour is None or hour > self._hour:
            self._hour = hour
        self._last = price
        if not self.ready:
            return None
        want = calm_trend(list(self._closes), {"lookback": self.lookback, "er_min": self.er_min})[-1]
        return Target.LONG if want > 0 else Target.FLAT

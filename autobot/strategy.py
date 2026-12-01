"""The bot's live strategy: decides whether we want to hold coins (LONG) or just cash (FLAT).

How much to buy or sell is NOT decided here; risk.py does that, within your limits.
Pick one with STRATEGY in your .env file:
- sma_cross (default): a simple placeholder, not a money-maker.
- calm_trend: an earlier lab near-miss (trend following). It has NOT passed the lab's luck check.
- lower_wick: the lab's most consistent candidate so far (buy after an hour that plunged but closed
  near its high, hold 24 hours). It has NOT passed the luck check either; it is here so you can
  watch it in paper mode, not because it is proven.
Use the strategy lab (autobot/research) to test ideas before changing this.
"""

from __future__ import annotations

from collections import deque
from collections.abc import Callable, Iterable
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from enum import Enum
from typing import Protocol

from .research.data import Candle
from .research.strategies import calm_trend, lower_wick_reversal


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
    def history_hours(self) -> int:
        """How many past hours to download at startup (the lookback plus two days of spare)."""
        return self.lookback + 48

    def warm_up_candles(self, candles: Iterable[Candle]) -> None:
        """Load finished hourly candles (oldest first); only their closing prices are used."""
        self.warm_up_closes(c.close for c in candles)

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


# A function that returns the official (high, low, close) of the 1-hour candle starting at a given
# time, or None if it is not available yet. The bot passes one that asks OKX.
HourSource = Callable[[datetime], tuple[float, float, float] | None]


class LowerWickStrategy:
    """Buy after an hour that plunged but closed near its high; hold `hold_hours`, then sell.

    This is the lab's `lower_wick_reversal`, unchanged: the live decision is computed by the very same
    function the lab tested, on hourly bars (high, low, close).
    "Plunged" = the hour's low was more than `k` times the usual hourly move below the previous close.
    "Closed near its high" = the close is in the top 30% of the hour's range.

    The bot sees a price every 30 seconds. At the end of each hour this class asks OKX for that hour's
    official candle (its true high and low); if OKX has not published it yet, it uses the highest and
    lowest prices it saw itself, which can miss very short spikes. The Events table says which was used.
    """

    name = "lower_wick"
    USUAL_MOVE_HOURS = 168  # the lab measures "the usual hourly move" over the last week

    def __init__(self, k: float, hold_hours: int, hour_source: HourSource | None = None) -> None:
        """Set how big the plunge must be (k, e.g. 3) and how long to hold afterwards (e.g. 24 hours)."""
        if k <= 0 or hold_hours < 1:
            raise ValueError("need k > 0 and hold_hours >= 1")
        self.k = k
        self.hold = hold_hours
        self.hour_source = hour_source
        # Enough hours to measure the usual move and to remember a signal still being held.
        size = self.USUAL_MOVE_HOURS + 3 * hold_hours + 2
        self._highs: deque[float] = deque(maxlen=size)
        self._lows: deque[float] = deque(maxlen=size)
        self._closes: deque[float] = deque(maxlen=size)
        self._hour: datetime | None = None  # start of the hour we are collecting prices for
        self._tick_high = self._tick_low = self._tick_last = 0.0  # what we saw ourselves this hour
        self._want: Target | None = None
        self.last_bar_source = ""  # "okx" or "own ticks": where the last finished hour's bar came from
        self._notes: list[str] = []  # messages for the bot to save in the Events table

    @property
    def history_hours(self) -> int:
        """How many past hours to download at startup."""
        return self._closes.maxlen or 0

    @property
    def ready(self) -> bool:
        """True once a full week of hourly bars is known (needed to measure the usual move)."""
        return len(self._closes) > self.USUAL_MOVE_HOURS + 1

    def warm_up_candles(self, candles: Iterable[Candle]) -> None:
        """Load finished hourly candles (oldest first), e.g. from OKX history, so it can decide at once."""
        for c in candles:
            self._add_bar(c.high, c.low, c.close)
        self._decide()

    def _add_bar(self, high: float, low: float, close: float) -> None:
        """Remember one finished hour."""
        self._highs.append(float(high))
        self._lows.append(float(low))
        self._closes.append(float(close))

    def _decide(self) -> None:
        """Run the lab's function on the remembered hours and keep its latest answer."""
        if not self.ready:
            self._want = None
            return
        exposure = lower_wick_reversal(
            list(self._closes),
            {"k": self.k, "hold": self.hold, "highs": list(self._highs), "lows": list(self._lows)},
        )
        self._want = Target.LONG if exposure[-1] > 0 else Target.FLAT

    def _finish_hour(self, hour: datetime, seen_ourselves: bool) -> None:
        """The hour starting at `hour` has ended: store its bar, OKX's official one if possible.

        `seen_ourselves` is True for the hour we were collecting prices for; for hours we missed
        (bot offline) there is nothing of our own to fall back on, so such an hour is skipped if
        OKX cannot provide it.
        """
        bar = None
        if self.hour_source is not None:
            try:
                bar = self.hour_source(hour)
            except Exception:  # noqa: BLE001 - any problem fetching just means: use our own prices
                bar = None
        if bar is not None:
            self.last_bar_source = "okx"
            self._add_bar(*bar)
        elif seen_ourselves:
            self.last_bar_source = "own ticks"
            self._add_bar(self._tick_high, self._tick_low, self._tick_last)
        else:
            self.last_bar_source = "missing hour skipped (bot was offline and OKX had no candle)"
        self._notes.append(f"lower_wick: hour {hour:%Y-%m-%d %H:00} UTC finished, bar from {self.last_bar_source}")

    def pop_notes(self) -> list[str]:
        """Hand over (and forget) the messages collected since last time, for the Events table."""
        notes, self._notes = self._notes, []
        return notes

    def update(self, price: Decimal, ts: datetime) -> Target | None:
        """Add a price seen at time `ts`; return the target, or None while warming up."""
        p = float(price)
        hour = ts.astimezone(timezone.utc).replace(minute=0, second=0, microsecond=0)
        if self._hour is not None and hour > self._hour:
            self._finish_hour(self._hour, seen_ourselves=True)
            missed = self._hour + timedelta(hours=1)
            while missed < hour and hour - missed <= timedelta(hours=self.history_hours):
                self._finish_hour(missed, seen_ourselves=False)  # fill hours the bot was offline
                missed += timedelta(hours=1)
            before = self._want
            self._decide()
            if self._want is not before and self._want is not None:
                self._notes.append(f"lower_wick: decision changed to {self._want.value.upper()}")
        if self._hour is None or hour > self._hour:
            self._hour = hour
            self._tick_high = self._tick_low = p
        self._tick_high, self._tick_low, self._tick_last = max(self._tick_high, p), min(self._tick_low, p), p
        return self._want

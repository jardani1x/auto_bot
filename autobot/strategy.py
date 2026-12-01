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
from .research.strategies import calm_trend, hold_step, lower_wick_triggers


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


# A function that returns the official (high, low, close) of every finished 1-hour candle it can find
# from `first` to `last` (both are the start times of hours), keyed by start time. Hours it cannot
# find are simply missing from the answer. The bot passes one that asks OKX in a single download.
Bar = tuple[float, float, float]
HourSource = Callable[[datetime, datetime], dict[datetime, Bar]]

HOUR = timedelta(hours=1)


def hour_start(ts: datetime) -> datetime:
    """The start of the UTC hour that `ts` falls in, e.g. 10:42:13 -> 10:00:00."""
    return ts.astimezone(timezone.utc).replace(minute=0, second=0, microsecond=0)


class LowerWickStrategy:
    """Buy after an hour that plunged but closed near its high; hold `hold_hours`, then sell.

    This is the lab's `lower_wick_reversal`, unchanged: each finished hour goes through the very same
    signal function (`lower_wick_triggers`) and holding rule (`hold_step`) that the lab tested.
    "Plunged" = the hour's low was more than `k` times the usual hourly move below the previous close.
    "Closed near its high" = the close is in the top 30% of the hour's range.

    The bot sees a price every 30 seconds. When an hour ends this class asks OKX for that hour's
    official candle (its true high and low). If OKX has not published it yet, it asks again on each
    price for up to `WAIT_FOR_OKX` (5 minutes); after that it uses the highest and lowest prices it saw
    itself, which can miss very short spikes. The Events table says which was used.
    """

    name = "lower_wick"
    USUAL_MOVE_HOURS = 168  # the lab measures "the usual hourly move" over the last week
    SIGNAL_HOURS = USUAL_MOVE_HOURS + 2  # hours needed to judge one hour: the week before it, plus itself
    WAIT_FOR_OKX = timedelta(minutes=5)

    def __init__(self, k: float, hold_hours: int, hour_source: HourSource | None = None) -> None:
        """Set how big the plunge must be (k, e.g. 3) and how long to hold afterwards (e.g. 24 hours)."""
        if k <= 0 or hold_hours < 1:
            raise ValueError("need k > 0 and hold_hours >= 1")
        self.k = k
        self.hold = hold_hours
        self.hour_source = hour_source
        self._highs: deque[float] = deque(maxlen=self.SIGNAL_HOURS)
        self._lows: deque[float] = deque(maxlen=self.SIGNAL_HOURS)
        self._closes: deque[float] = deque(maxlen=self.SIGNAL_HOURS)
        # The holding clock, carried hour by hour exactly like the lab's: are we in, and for how long.
        self._pos, self._held = 0.0, 0
        self._last_bar_hour: datetime | None = None  # start of the newest hour stored as a bar
        self._hour: datetime | None = None  # start of the hour we are collecting prices for
        self._tick_high = self._tick_low = self._tick_last = 0.0  # what we saw ourselves this hour
        self._own: dict[datetime, Bar] = {}  # finished hours we saw ourselves, not stored yet
        self._want: Target | None = None
        self.last_bar_source = ""  # "okx" or "own ticks": where the last finished hour's bar came from
        self._notes: list[str] = []  # messages for the bot to save in the Events table

    @property
    def history_hours(self) -> int:
        """How many past hours to download at startup (and the most it will fill after a gap).

        More than the signal needs, so the holding clock has settled into the lab's rhythm by the end.
        """
        return self.SIGNAL_HOURS + 10 * self.hold

    @property
    def ready(self) -> bool:
        """True once a full week of hourly bars is known (needed to measure the usual move)."""
        return len(self._closes) >= self.SIGNAL_HOURS

    def warm_up_candles(self, candles: Iterable[Candle]) -> None:
        """Load finished hourly candles (oldest first), e.g. from OKX history, so it can decide at once."""
        for c in candles:
            hour = datetime.fromtimestamp(c.ts / 1000, tz=timezone.utc)
            if self._last_bar_hour is None or hour > self._last_bar_hour:
                self._add_bar(hour, (c.high, c.low, c.close))
        self._refresh_want()

    def _add_bar(self, hour: datetime, bar: Bar) -> None:
        """Store one finished hour, then move the holding clock on by one hour, as the lab does."""
        high, low, close = (float(x) for x in bar)
        self._highs.append(high)
        self._lows.append(low)
        self._closes.append(close)
        self._last_bar_hour = hour
        if self.ready:
            closes = list(self._closes)
            p = {"k": self.k, "highs": list(self._highs), "lows": list(self._lows)}
            signal = lower_wick_triggers(closes, p)[-1]
            self._pos, self._held = hold_step(self._pos, self._held, signal, self.hold)

    def _refresh_want(self) -> None:
        """Turn the holding clock into an answer for the bot, and note it when the answer changes."""
        before = self._want
        self._want = None if not self.ready else (Target.LONG if self._pos > 0 else Target.FLAT)
        if self._want is not before and self._want is not None and before is not None:
            self._notes.append(f"lower_wick: decision changed to {self._want.value.upper()}")

    def _ask_okx(self, first: datetime, last: datetime) -> tuple[dict[datetime, Bar], bool]:
        """Ask the hour source for hours `first`..`last`. Returns (bars found, whether the asking worked)."""
        if self.hour_source is None:
            return {}, False
        try:
            return self.hour_source(first, last), True
        except Exception:  # noqa: BLE001 - any problem fetching just means: use our own prices
            return {}, False

    def _catch_up(self, now_hour: datetime, ts: datetime) -> None:
        """Store every finished hour before `now_hour` that is not stored yet, OKX's bar where possible.

        If OKX answered but has not published the newest finished hour yet, it waits (asks again on
        the next price) for up to WAIT_FOR_OKX, so the decision uses the true high and low.
        """
        if self._last_bar_hour is not None:
            first = self._last_bar_hour + HOUR
        elif self._own:
            first = min(self._own)
        else:
            return  # nothing finished yet
        oldest_allowed = now_hour - self.history_hours * HOUR
        if first < oldest_allowed:
            self._notes.append(f"lower_wick: offline too long; only the last {self.history_hours} hours are filled")
            first = oldest_allowed
        last = now_hour - HOUR
        if first > last:
            return
        bars, asked_ok = self._ask_okx(first, last)
        if asked_ok and last not in bars and ts - now_hour < self.WAIT_FOR_OKX:
            return  # OKX is reachable but this hour's candle is not out yet: try again on the next price
        filled = skipped = 0
        hour = first
        while hour <= last:
            if hour in bars:
                bar, self.last_bar_source = bars[hour], "okx"
            elif hour in self._own:
                bar, self.last_bar_source = self._own[hour], "own ticks"
            else:
                bar, self.last_bar_source = None, "missing hour skipped (no prices of ours and OKX had no candle)"
            if bar is not None:
                self._add_bar(hour, bar)
            if hour < last:  # count the earlier hours this catch-up filled in (after a gap)
                filled, skipped = filled + (bar is not None), skipped + (bar is None)
            hour += HOUR
        self._own = {h: b for h, b in self._own.items() if h > last}
        if filled or skipped:
            self._notes.append(f"lower_wick: filled {filled} earlier hours, skipped {skipped} it could not get")
        self._notes.append(f"lower_wick: hour {last:%Y-%m-%d %H:00} UTC finished, bar from {self.last_bar_source}")
        self._refresh_want()

    def pop_notes(self) -> list[str]:
        """Hand over (and forget) the messages collected since last time, for the Events table."""
        notes, self._notes = self._notes, []
        return notes

    def update(self, price: Decimal, ts: datetime) -> Target | None:
        """Add a price seen at time `ts`; return the target, or None while warming up."""
        p = float(price)
        hour = hour_start(ts)
        if self._last_bar_hour is not None and hour <= self._last_bar_hour:
            return self._want  # this hour is already stored (our clock is a little behind OKX's)
        if self._hour is None or hour > self._hour:
            if self._hour is not None:
                self._own[self._hour] = (self._tick_high, self._tick_low, self._tick_last)
            self._hour = hour
            self._tick_high = self._tick_low = p
        self._tick_high, self._tick_low, self._tick_last = max(self._tick_high, p), min(self._tick_low, p), p
        self._catch_up(hour, ts)
        return self._want

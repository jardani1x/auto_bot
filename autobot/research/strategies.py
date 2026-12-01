"""Candidate strategies. Each turns a list of closing prices into a target exposure per bar (0 = flat,
1 = fully long; spot only, no shorting or leverage).

Rule for every strategy: exposure[i] may use closes[0..i] only. The backtester applies exposure[i]
to the return from bar i to bar i+1, so there is no look-ahead. A test checks this for every strategy.

Sources for the ideas (not for parameters, which are tested here, not copied):
- Time-series momentum: Moskowitz, Ooi & Pedersen, "Time Series Momentum", JFE 2012.
- Volatility scaling: Moreira & Muir, "Volatility-Managed Portfolios", JF 2017.
- Breakout (Donchian channel): classic trend-following rule, e.g. the 1980s "Turtle" system.
- Short-term reversal: Lehmann 1990; Jegadeesh 1990.
- Moving-average crossover: the paper bot's current placeholder.
- Efficiency ratio (how "straight" the price path is): Kaufman, "Trading Systems and Methods".
- Volatility squeeze then breakout: a common chartist idea (e.g. Bollinger's "squeeze").
- Day-of-week effects in crypto: e.g. Caporale & Plastun, "The day of the week effect in the
  cryptocurrency market", Finance Research Letters 2019 (weak and unstable, so it is learned from
  recent history here, not hard-coded).
- Staying out of turbulent markets: Moreira & Muir 2017 (above); volatility clustering (Engle 1982).
- Overreaction after big falls: De Bondt & Thaler, "Does the Stock Market Overreact?", JF 1985.
- Turn-of-the-month effect: Ariel, "A Monthly Effect in Stock Returns", JFE 1987.
- RSI: Wilder, "New Concepts in Technical Trading Systems", 1978.
- Volatility targeting: Moreira & Muir 2017 (above), applied to plain holding.
- Pairs / relative value: Gatev, Goetzmann & Rouwenhorst, "Pairs Trading", RFS 2006.
- Relative strength: Jegadeesh & Titman, "Returns to Buying Winners and Selling Losers", JF 1993.
- Lead-lag between markets: Lo & MacKinlay, "When Are Contrarian Profits Due to Stock Market
  Overreaction?", RFS 1990 (big assets' moves show up later in smaller ones).

The "candidate" strategies at the bottom (trend_vote, calm_trend, squeeze_breakout, then the
non-trend group weekday_season, vol_regime, crash_rebound, chop_reversion) are this project's own
combinations of those building blocks. Honest note: none of the pieces is new, and a
new combination is not the same as an edge. They only earn a place in the bot if the lab passes them.
"""

from __future__ import annotations

import calendar
import math
import time
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass
from itertools import product
from typing import Any

REBALANCE_BAND = 0.1
DAY_MS = 86_400_000

Signal = Callable[[list[float], dict[str, Any]], list[float]]


def _prefix(xs: list[float]) -> list[float]:
    """Running totals: [1, 2, 3] becomes [0, 1, 3, 6]. Makes moving averages fast to compute."""
    p = [0.0]
    for x in xs:
        p.append(p[-1] + x)
    return p


def rolling_mean(xs: list[float], n: int) -> list[float | None]:
    """Moving average over the last `n` prices (None until there are `n` prices)."""
    p = _prefix(xs)
    return [None if i + 1 < n else (p[i + 1] - p[i + 1 - n]) / n for i in range(len(xs))]


def rolling_std(xs: list[float], n: int) -> list[float | None]:
    """How much prices wobbled over the last `n` bars (standard deviation)."""
    p = _prefix(xs)
    p2 = _prefix([x * x for x in xs])
    out: list[float | None] = []
    for i in range(len(xs)):
        if i + 1 < n:
            out.append(None)
            continue
        s, s2 = p[i + 1] - p[i + 1 - n], p2[i + 1] - p2[i + 1 - n]
        var = max(0.0, (s2 - s * s / n) / (n - 1))
        out.append(math.sqrt(var))
    return out


def log_returns(closes: list[float]) -> list[float]:
    """Bar-to-bar price changes in 'log' form, which add up neatly over time."""
    return [0.0] + [math.log(closes[i] / closes[i - 1]) for i in range(1, len(closes))]


def buy_and_hold(closes: list[float], _: dict[str, Any]) -> list[float]:
    """The benchmark: always fully invested. Every other strategy must beat this."""
    return [1.0] * len(closes)


def sma_cross(closes: list[float], p: dict[str, Any]) -> list[float]:
    """Hold when the short moving average is above the long one (a simple trend signal)."""
    fast, slow = rolling_mean(closes, p["fast"]), rolling_mean(closes, p["slow"])
    return [1.0 if f is not None and s is not None and f > s else 0.0 for f, s in zip(fast, slow)]


def tsmom(closes: list[float], p: dict[str, Any]) -> list[float]:
    """Momentum: hold if the price is higher than it was `lookback` bars ago."""
    n = p["lookback"]
    return [1.0 if i >= n and closes[i] > closes[i - n] else 0.0 for i in range(len(closes))]


def vol_trend(closes: list[float], p: dict[str, Any]) -> list[float]:
    """Momentum signal scaled down when recent volatility is above a target (never levered above 1)."""
    n, vw, target, bars_per_year = p["lookback"], p["vol_window"], p["target_vol"], p["bars_per_year"]
    vol = rolling_std(log_returns(closes), vw)
    out, pos = [], 0.0
    for i in range(len(closes)):
        v = vol[i]
        if i < n or v is None or v <= 0 or closes[i] <= closes[i - n]:
            want = 0.0
        else:
            want = min(1.0, target / (v * math.sqrt(bars_per_year)))
        # Rebalance only on a meaningful change, otherwise tiny daily resizes eat the edge in fees.
        if want == 0.0 or abs(want - pos) > REBALANCE_BAND:
            pos = want
        out.append(pos)
    return out


def donchian(closes: list[float], p: dict[str, Any]) -> list[float]:
    """Enter on a close above the prior n-bar high close; exit on a close below the prior n/2-bar low close."""
    n = p["n"]
    exit_n = max(2, n // 2)
    out, pos = [], 0.0
    for i in range(len(closes)):
        if i >= n:
            if pos == 0.0 and closes[i] > max(closes[i - n : i]):
                pos = 1.0
            elif pos == 1.0 and closes[i] < min(closes[i - exit_n : i]):
                pos = 0.0
        out.append(pos)
    return out


def mean_reversion(closes: list[float], p: dict[str, Any]) -> list[float]:
    """Buy when price is z standard deviations below its rolling mean; exit when back at the mean."""
    w, z_in = p["window"], p["z"]
    mean, std = rolling_mean(closes, w), rolling_std(closes, w)
    out, pos = [], 0.0
    for i in range(len(closes)):
        m, s = mean[i], std[i]
        if m is not None and s is not None and s > 0:
            z = (closes[i] - m) / s
            if pos == 0.0 and z < -z_in:
                pos = 1.0
            elif pos == 1.0 and z >= 0:
                pos = 0.0
        out.append(pos)
    return out


def efficiency_ratio(closes: list[float], n: int) -> list[float | None]:
    """How straight the price path was over the last `n` bars, from 0 (pure zig-zag) to 1 (a straight line).

    It is the net move divided by the total distance travelled. Example: up 10 then down 10 = 0.
    """
    steps = [0.0] + [abs(closes[i] - closes[i - 1]) for i in range(1, len(closes))]
    path = _prefix(steps)
    out: list[float | None] = []
    for i in range(len(closes)):
        if i < n:
            out.append(None)
            continue
        travelled = path[i + 1] - path[i + 1 - n]
        out.append(abs(closes[i] - closes[i - n]) / travelled if travelled > 0 else 0.0)
    return out


def trend_vote(closes: list[float], p: dict[str, Any]) -> list[float]:
    """Candidate 1: ask several momentum lookbacks to vote; hold the fraction that say "up".

    Why it might work: no single lookback has to be guessed right, so there is less to overfit.
    Example: 3 of 5 lookbacks up = hold 60%.
    """
    horizons = p["horizons"]
    out = []
    for i in range(len(closes)):
        votes = sum(1 for n in horizons if i >= n and closes[i] > closes[i - n])
        out.append(votes / len(horizons))
    return out


def calm_trend(closes: list[float], p: dict[str, Any]) -> list[float]:
    """Candidate 2: momentum, but only when the trend is "clean" (efficiency ratio above `er_min`).

    Why it might work: in choppy markets momentum gets whipsawed and pays fees on every flip;
    sitting those periods out could keep the trend profits and skip the losses.
    """
    n, er_min = p["lookback"], p["er_min"]
    er = efficiency_ratio(closes, n)
    out = []
    for i in range(len(closes)):
        e = er[i]
        out.append(1.0 if e is not None and e >= er_min and closes[i] > closes[i - n] else 0.0)
    return out


def squeeze_breakout(closes: list[float], p: dict[str, Any]) -> list[float]:
    """Candidate 3: after an unusually quiet spell, buy a breakout above the recent high.

    "Quiet" = short-term wobble (last n bars) below `squeeze` times the long-term wobble (last 4n bars).
    Exit like the breakout strategy: on a close below the low of the last n/2 bars.
    Why it might work: quiet periods often end in a big move; this only joins upward ones.
    """
    n, squeeze = p["n"], p["squeeze"]
    lr = log_returns(closes)
    short_vol, long_vol = rolling_std(lr, n), rolling_std(lr, 4 * n)
    exit_n = max(2, n // 2)
    out, pos = [], 0.0
    for i in range(len(closes)):
        if i >= n:
            # Was the market quiet just BEFORE this bar? (Uses bar i-1, so the breakout bar itself
            # does not count against the "quiet" test.)
            sv, lv = short_vol[i - 1], long_vol[i - 1]
            quiet = sv is not None and lv is not None and lv > 0 and sv < squeeze * lv
            if pos == 0.0 and quiet and closes[i] > max(closes[i - n : i]):
                pos = 1.0
            elif pos == 1.0 and closes[i] < min(closes[i - exit_n : i]):
                pos = 0.0
        out.append(pos)
    return out


# --- non-trend candidates ---------------------------------------------------------------
# The four trend strategies (tsmom, vol_trend, donchian, calm_trend) all failed on BTC and were
# retired, so the strategies below deliberately do NOT ask "has the price been going up?".


def bar_times(closes: list[float], p: dict[str, Any]) -> list[int]:
    """The start time of every bar in milliseconds since 1970 (UTC).

    The lab passes the real candle times in p["times"]. Without them (e.g. in tests), it pretends the
    bars are evenly spaced starting on 1970-01-01, using p["bars_per_year"] to know the bar length.
    """
    times = p.get("times")
    if times is not None:
        if len(times) != len(closes):
            raise ValueError("times and closes must be the same length")
        return list(times)
    bar_ms = round(365 * DAY_MS / p["bars_per_year"])
    return [i * bar_ms for i in range(len(closes))]


def weekday_of(ts_ms: int) -> int:
    """Day of the week for a time in milliseconds: 0 = Monday ... 6 = Sunday (UTC).

    Day 0 of 1970 was a Thursday, which is why 3 is added.
    """
    return (ts_ms // DAY_MS + 3) % 7


def weekday_season(closes: list[float], p: dict[str, Any]) -> list[float]:
    """Candidate 4 (calendar): hold only on days of the week that clearly made money over the last `weeks` weeks.

    "Clearly" = that day's average hourly return is at least `t_min` standard errors above zero
    (a t-statistic). Without this, about half of the days would look good by pure chance.
    Example: if over the past year Mondays clearly rose, hold from Monday 00:00 to 23:59 UTC, flat
    otherwise. The good days are re-learned every bar from past data only, so a fading pattern is dropped.
    Why it might work: crypto trading activity has a weekly rhythm (weekends are thinner).
    Why it might not: published day-of-week effects in crypto are weak and come and go.
    """
    times = bar_times(closes, p)
    window_ms, t_min = p["weeks"] * 7 * DAY_MS, p["t_min"]
    bar_ms = round(365 * DAY_MS / p["bars_per_year"])
    sums, squares, counts = [0.0] * 7, [0.0] * 7, [0] * 7
    recent: deque[tuple[int, int, float]] = deque()  # (time, weekday, return) of bars inside the window
    out = []
    for i in range(len(closes)):
        if i > 0:
            # The move from bar i-1's close to bar i's close happened during bar i.
            r, wd = math.log(closes[i] / closes[i - 1]), weekday_of(times[i])
            recent.append((times[i], wd, r))
            sums[wd] += r
            squares[wd] += r * r
            counts[wd] += 1
        while recent and recent[0][0] <= times[i] - window_ms:
            _, wd_old, r_old = recent.popleft()
            sums[wd_old] -= r_old
            squares[wd_old] -= r_old * r_old
            counts[wd_old] -= 1
        enough_history = times[i] - times[0] >= window_ms
        day = weekday_of(times[i] + bar_ms)  # the day the NEXT bar falls on (a time, not a price)
        out.append(1.0 if enough_history and day_t_stat(sums[day], squares[day], counts[day]) > t_min else 0.0)
    return out


def day_t_stat(total: float, squares: float, count: int) -> float:
    """How many standard errors the average return is above zero (0 if there is too little data)."""
    if count < 10:
        return 0.0
    mean = total / count
    var = (squares - count * mean * mean) / (count - 1)
    return mean / math.sqrt(var / count) if var > 0 else 0.0


def vol_regime(closes: list[float], p: dict[str, Any]) -> list[float]:
    """Candidate 5 (risk regime): hold only while the market is calmer than usual; step aside in storms.

    "Calm" = wobble over the last `short` bars below `calm` times the wobble over the last 30 days.
    To avoid flipping in and out (and paying fees each time), it only leaves once the wobble is 25%
    above that line. It ignores whether prices went up or down.
    Why it might work: big crashes tend to happen in already-stormy markets (volatility clusters).
    Why it might not: you also miss the sharp rebounds, which happen in stormy markets too.
    """
    short, calm = p["short"], p["calm"]
    lr = log_returns(closes)
    sv, lv = rolling_std(lr, short), rolling_std(lr, 720)
    out, pos = [], 0.0
    for i in range(len(closes)):
        s, long_ = sv[i], lv[i]
        if s is not None and long_ is not None and long_ > 0:
            ratio = s / long_
            if pos == 0.0 and ratio < calm:
                pos = 1.0
            elif pos == 1.0 and ratio > calm * 1.25:
                pos = 0.0
        out.append(pos)
    return out


def rolling_max(xs: list[float], n: int) -> list[float]:
    """Highest value over the last `n` items, including the current one (fast, using a queue)."""
    q: deque[int] = deque()  # positions of candidates for the maximum, highest value first
    out = []
    for i, x in enumerate(xs):
        while q and xs[q[-1]] <= x:
            q.pop()
        q.append(i)
        if q[0] <= i - n:
            q.popleft()
        out.append(xs[q[0]])
    return out


def crash_rebound(closes: list[float], p: dict[str, Any]) -> list[float]:
    """Candidate 6 (contrarian): after a fall of `drop` (e.g. 10%) from the high of the last `look` bars,
    buy and hold for exactly `hold` bars, then sell, whatever happens.

    Why it might work: panics overshoot, and forced sellers (liquidations) push prices below fair value.
    Why it might not: sometimes a crash is the start of a much bigger fall ("catching a falling knife").
    """
    look, drop, hold = p["look"], p["drop"], p["hold"]
    high = rolling_max(closes, look)
    out, pos, held = [], 0.0, 0
    for i in range(len(closes)):
        if pos == 1.0:
            held += 1
            if held >= hold:
                pos, held = 0.0, 0
        elif i >= look and closes[i] <= (1 - drop) * high[i]:
            pos, held = 1.0, 0
        out.append(pos)
    return out


def chop_reversion(closes: list[float], p: dict[str, Any]) -> list[float]:
    """Candidate 7 (regime + reversal): buy dips, but ONLY when the market is choppy.

    Choppy = efficiency ratio over `n` bars below `er_max` (price zig-zags instead of going somewhere).
    Buy when price is `z` standard deviations below its `n`-bar average; sell when it is back at the
    average, or when the market stops being choppy (a real trend may be starting: cut the loss).
    Why it might work: it is the mirror image of calm_trend, trading the choppy spells trend rules lose in.
    Why it might not: plain mean_reversion already failed; the choppy filter may not be enough.
    """
    n, er_max, z_in = p["n"], p["er_max"], p["z"]
    er = efficiency_ratio(closes, n)
    mean, std = rolling_mean(closes, n), rolling_std(closes, n)
    out, pos = [], 0.0
    for i in range(len(closes)):
        e, m, s = er[i], mean[i], std[i]
        if e is not None and m is not None and s is not None and s > 0:
            z = (closes[i] - m) / s
            if pos == 0.0 and e < er_max and z < -z_in:
                pos = 1.0
            elif pos == 1.0 and (z >= 0 or e > 2 * er_max):
                pos = 0.0
        out.append(pos)
    return out


# --- round 3: ten more ideas, each different from the 13 above -------------------------------
# Goal set by the user: at least +5% after fees and at least 40% winning trades on unseen data.
# Several of these are "buy a dip, sell on the bounce" ideas, which usually win often but small;
# others try to avoid the big losses instead. Three compare BTC with ETH ("other" market).


def month_turn(closes: list[float], p: dict[str, Any]) -> list[float]:
    """Idea 1 (calendar): hold only around the turn of the month: the last `before` days and first `after` days.

    Why it might work: salaries, fund flows and monthly rebalancing land around the month's end.
    Why it might not: shown in stocks; in crypto the evidence is thin. Only ~12 trades a year.
    """
    times = bar_times(closes, p)
    bar_ms = round(365 * DAY_MS / p["bars_per_year"])
    before, after = p["before"], p["after"]
    out = []
    for i in range(len(closes)):
        day = time.gmtime((times[i] + bar_ms) // 1000)  # the NEXT bar's date (a time, not a price)
        days_in_month = calendar.monthrange(day.tm_year, day.tm_mon)[1]
        near_turn = day.tm_mday > days_in_month - before or day.tm_mday <= after
        out.append(1.0 if near_turn else 0.0)
    return out


def dip_in_uptrend(closes: list[float], p: dict[str, Any]) -> list[float]:
    """Idea 2 (pullback): in a market above its 30-day average, buy a short sharp dip; sell on the bounce.

    Dip = price `z` standard deviations below its `window`-bar average. Sell when back at that average,
    or if the price falls below the 30-day average (the uptrend may be over).
    Why it might work: dips in a rising market are often bought back quickly, so many small wins.
    Why it might not: occasionally the "dip" is the start of a crash, and one big loss wipes many wins.
    """
    w, z_in = p["window"], p["z"]
    mean, std, month_mean = rolling_mean(closes, w), rolling_std(closes, w), rolling_mean(closes, 720)
    out, pos = [], 0.0
    for i in range(len(closes)):
        m, s, mm = mean[i], std[i], month_mean[i]
        if m is not None and s is not None and mm is not None and s > 0:
            z = (closes[i] - m) / s
            if pos == 0.0 and closes[i] > mm and z < -z_in:
                pos = 1.0
            elif pos == 1.0 and (z >= 0 or closes[i] < mm):
                pos = 0.0
        out.append(pos)
    return out


def shock_reversal(closes: list[float], p: dict[str, Any]) -> list[float]:
    """Idea 3 (one-hour panic): after a single hour that falls more than `k` times the usual hourly move,
    buy and hold for `hold` hours.

    Why it might work: one-hour crashes are often forced selling (liquidations) that partly reverses.
    Why it might not: sometimes the shock is real news and the price keeps falling.
    """
    k, hold = p["k"], p["hold"]
    lr = log_returns(closes)
    usual = rolling_std(lr, 168)
    out, pos, held = [], 0.0, 0
    for i in range(len(closes)):
        if pos == 1.0:
            held += 1
            if held >= hold:
                pos, held = 0.0, 0
        else:
            u = usual[i - 1] if i > 0 else None  # the usual move BEFORE this hour, so the shock itself is not in it
            if u is not None and u > 0 and lr[i] < -k * u:
                pos, held = 1.0, 0
        out.append(pos)
    return out


def rsi(closes: list[float], n: int) -> list[float | None]:
    """Relative Strength Index (Wilder): 0-100; below 30 = fallen a lot lately, above 70 = risen a lot."""
    out: list[float | None] = [None] * len(closes)
    gain = loss = 0.0
    for i in range(1, len(closes)):
        change = closes[i] - closes[i - 1]
        up, down = max(change, 0.0), max(-change, 0.0)
        if i <= n:
            gain, loss = gain + up / n, loss + down / n
            if i < n:
                continue
        else:
            gain, loss = (gain * (n - 1) + up) / n, (loss * (n - 1) + down) / n
        out[i] = 100.0 if loss == 0 else 100 - 100 / (1 + gain / loss)
    return out


def rsi_reversal(closes: list[float], p: dict[str, Any]) -> list[float]:
    """Idea 4 (classic high-win-rate rule): buy when RSI(`n`) drops below `low`, sell when it rises above 50.

    Honest note: this is a cousin of mean_reversion (which failed), measured a different way.
    It is included because it is the best-known rule for a high win rate.
    """
    n, low = p["n"], p["low"]
    r = rsi(closes, n)
    out, pos = [], 0.0
    for v in r:
        if v is not None:
            if pos == 0.0 and v < low:
                pos = 1.0
            elif pos == 1.0 and v > 50:
                pos = 0.0
        out.append(pos)
    return out


def trailing_stop_hold(closes: list[float], p: dict[str, Any]) -> list[float]:
    """Idea 5 (risk control): hold, but sell if the price falls `stop` (e.g. 15%) below its best since
    buying; buy again after waiting `cooldown` hours.

    Why it might work: avoids sitting through the worst part of big crashes.
    Why it might not: often sells near the bottom and buys back higher (whipsaw).
    """
    stop, cooldown = p["stop"], p["cooldown"]
    out, pos, best, waited = [], 1.0, closes[0] if closes else 0.0, 0
    for c in closes:
        if pos == 1.0:
            best = max(best, c)
            if c < (1 - stop) * best:
                pos, waited = 0.0, 0
        else:
            waited += 1
            if waited >= cooldown:
                pos, best = 1.0, c
        out.append(pos)
    return out


def vol_target_hold(closes: list[float], p: dict[str, Any]) -> list[float]:
    """Idea 6 (position sizing): always hold some, sized so the expected yearly wobble is `target`.

    Example: target 50%, recent wobble 100% a year -> hold half. Never above 100% (no borrowing).
    Resizes only on a change bigger than 10% of the account, to keep fees down.
    Why it might work: crypto losses bunch up in stormy periods; holding less then cuts drawdowns.
    Why it might not: in a falling market it still loses, only more slowly.
    """
    target, vw, bars_per_year = p["target_vol"], p["vol_window"], p["bars_per_year"]
    vol = rolling_std(log_returns(closes), vw)
    out, pos = [], 0.0
    for v in vol:
        want = 0.0 if v is None or v <= 0 else min(1.0, target / (v * math.sqrt(bars_per_year)))
        if abs(want - pos) > REBALANCE_BAND:
            pos = want
        out.append(pos)
    return out


def other_prices(closes: list[float], p: dict[str, Any]) -> list[float]:
    """The second market's closing prices (e.g. BTC when testing ETH), checked to line up with `closes`."""
    other = p["other"]
    if len(other) != len(closes):
        raise ValueError("the other market's prices and closes must be the same length")
    return list(other)


def ratio_reversion(closes: list[float], p: dict[str, Any]) -> list[float]:
    """Idea 7 (pairs): hold this coin when it is unusually cheap compared with the other coin.

    Cheap = the price ratio (e.g. ETH/BTC) is `z` standard deviations below its `window`-bar average.
    Sell when the ratio is back at its average.
    Why it might work: BTC and ETH move together; gaps between them have tended to close.
    Why it might not: the ratio can trend for years (ETH/BTC fell for most of 2022-2025).
    """
    w, z_in = p["window"], p["z"]
    other = other_prices(closes, p)
    ratio = [math.log(a / b) for a, b in zip(closes, other)]
    mean, std = rolling_mean(ratio, w), rolling_std(ratio, w)
    out, pos = [], 0.0
    for i in range(len(closes)):
        m, s = mean[i], std[i]
        if m is not None and s is not None and s > 0:
            z = (ratio[i] - m) / s
            if pos == 0.0 and z < -z_in:
                pos = 1.0
            elif pos == 1.0 and z >= 0:
                pos = 0.0
        out.append(pos)
    return out


def relative_strength(closes: list[float], p: dict[str, Any]) -> list[float]:
    """Idea 8 (winner of two): hold this coin only while it has beaten the other coin over the last
    `lookback` bars by more than `margin` (the margin stops it flipping on tiny differences).

    Why it might work: the stronger of two related coins has tended to stay stronger for a while.
    Why it might not: if both fall, holding the one that falls less still loses money.
    """
    n, margin = p["lookback"], p["margin"]
    other = other_prices(closes, p)
    out, pos = [], 0.0
    for i in range(len(closes)):
        if i >= n:
            edge = math.log(closes[i] / closes[i - n]) - math.log(other[i] / other[i - n])
            if pos == 0.0 and edge > margin:
                pos = 1.0
            elif pos == 1.0 and edge < -margin:
                pos = 0.0
        out.append(pos)
    return out


def leader_follow(closes: list[float], p: dict[str, Any]) -> list[float]:
    """Idea 9 (lead-lag): when the other coin jumps more than `jump` over the last `k` hours and this
    coin has not caught up, buy this coin and hold for `hold` hours.

    Why it might work: news often moves the bigger market first and the smaller one a little later.
    Why it might not: on large exchanges this gap is usually closed by fast traders within seconds.
    """
    k, jump, hold = p["k"], p["jump"], p["hold"]
    other = other_prices(closes, p)
    out, pos, held = [], 0.0, 0
    for i in range(len(closes)):
        if pos == 1.0:
            held += 1
            if held >= hold:
                pos, held = 0.0, 0
        elif i >= k:
            leader_move = other[i] / other[i - k] - 1
            own_move = closes[i] / closes[i - k] - 1
            if leader_move > jump and own_move < leader_move / 2:
                pos, held = 1.0, 0
        out.append(pos)
    return out


def deep_value(closes: list[float], p: dict[str, Any]) -> list[float]:
    """Idea 10 (long-term value): buy when the price is `gap` (e.g. 30%) below its `ma`-bar average;
    sell when it is back at that average.

    Why it might work: crypto has repeatedly recovered from deep discounts to its long-term average.
    Why it might not: few trades (maybe 1-3 in two years), so even a win says little; and a coin
    can stay "cheap" for years.
    """
    gap, n = p["gap"], p["ma"]
    mean = rolling_mean(closes, n)
    out, pos = [], 0.0
    for i in range(len(closes)):
        m = mean[i]
        if m is not None:
            if pos == 0.0 and closes[i] < (1 - gap) * m:
                pos = 1.0
            elif pos == 1.0 and closes[i] >= m:
                pos = 0.0
        out.append(pos)
    return out


@dataclass(frozen=True)
class Family:
    """One type of strategy plus the settings to try for it."""

    name: str
    signal: Signal
    grid: dict[str, list[Any]]
    idea: str
    benchmark: bool = False
    needs_bar_length: bool = False  # True if the strategy needs to know how long one bar is
    needs_other: bool = False  # True if it compares two markets (the lab skips it without a second market)

    def configs(self, bars_per_year: float) -> list[dict[str, Any]]:
        """Every combination of settings to try, e.g. fast=5 slow=50, fast=5 slow=100, ..."""
        keys = list(self.grid)
        out = []
        for values in product(*(self.grid[k] for k in keys)):
            cfg = dict(zip(keys, values))
            if self.name == "sma_cross" and cfg["fast"] >= cfg["slow"]:
                continue
            if self.needs_bar_length:
                cfg["bars_per_year"] = bars_per_year
            out.append(cfg)
        return out or [{}]


# Grids are in bars. With 1-hour bars: 24 = 1 day, 168 = 1 week, 720 = 30 days.
FAMILIES: list[Family] = [
    Family("buy_and_hold", buy_and_hold, {}, "Benchmark: just hold.", benchmark=True),
    Family("sma_cross", sma_cross, {"fast": [5, 10, 20], "slow": [50, 100, 200]}, "Current bot placeholder."),
    Family("tsmom", tsmom, {"lookback": [24, 72, 168, 336, 720]}, "Time-series momentum (MOP 2012)."),
    Family(
        "vol_trend",
        vol_trend,
        {"lookback": [72, 168, 336], "vol_window": [24, 168], "target_vol": [0.3, 0.5]},
        "Momentum, volatility-scaled (Moreira & Muir 2017).",
        needs_bar_length=True,
    ),
    Family("donchian", donchian, {"n": [24, 72, 168, 336]}, "Channel breakout trend following."),
    Family("mean_reversion", mean_reversion, {"window": [24, 72], "z": [1.5, 2.0, 2.5]}, "Short-term reversal."),
    # --- this project's own candidates (see the note at the top of this file) ---
    Family(
        "trend_vote",
        trend_vote,
        {"horizons": [[24, 72, 168], [72, 168, 336, 720], [24, 72, 168, 336, 720]]},
        "Candidate: several momentum lookbacks vote; hold the fraction saying up.",
    ),
    Family(
        "calm_trend",
        calm_trend,
        {"lookback": [72, 168, 336], "er_min": [0.1, 0.2, 0.3]},
        "Candidate: momentum only when the price path is clean, sit out choppy markets.",
    ),
    Family(
        "squeeze_breakout",
        squeeze_breakout,
        {"n": [24, 72], "squeeze": [0.6, 0.8]},
        "Candidate: buy an upside breakout that follows an unusually quiet spell.",
    ),
    # --- non-trend candidates (added after all four trend strategies failed on BTC) ---
    Family(
        "weekday_season",
        weekday_season,
        {"weeks": [26, 52, 104], "t_min": [1.0, 2.0]},
        "Candidate: hold only on the days of the week that clearly made money recently.",
        needs_bar_length=True,
    ),
    Family(
        "vol_regime",
        vol_regime,
        {"short": [24, 72], "calm": [0.8, 1.0]},
        "Candidate: hold only while the market is calmer than usual.",
    ),
    Family(
        "crash_rebound",
        crash_rebound,
        {"look": [72, 168], "drop": [0.1, 0.15], "hold": [72, 168]},
        "Candidate: buy after a sharp fall from the recent high, sell after a fixed time.",
    ),
    Family(
        "chop_reversion",
        chop_reversion,
        {"n": [72, 168], "er_max": [0.1, 0.2], "z": [1.5, 2.0]},
        "Candidate: buy dips only in choppy markets; leave if a trend starts.",
    ),
    # --- round 3: ten more ideas (user goal: >= +5% after fees and >= 40% winning trades) ---
    Family(
        "month_turn",
        month_turn,
        {"before": [1, 3], "after": [1, 3]},
        "Idea: hold only around the turn of the month.",
        needs_bar_length=True,
    ),
    Family(
        "dip_in_uptrend",
        dip_in_uptrend,
        {"window": [24, 72], "z": [1.5, 2.0]},
        "Idea: buy short dips while above the 30-day average; sell on the bounce.",
    ),
    Family(
        "shock_reversal",
        shock_reversal,
        {"k": [3, 4], "hold": [6, 24]},
        "Idea: buy right after a one-hour crash; sell after a fixed time.",
    ),
    Family(
        "rsi_reversal",
        rsi_reversal,
        {"n": [6, 14], "low": [20, 30]},
        "Idea: classic RSI dip buying (cousin of mean_reversion).",
    ),
    Family(
        "trailing_stop_hold",
        trailing_stop_hold,
        {"stop": [0.1, 0.2], "cooldown": [72, 336]},
        "Idea: hold, sell after a fall from the best price, buy back after a wait.",
    ),
    Family(
        "vol_target_hold",
        vol_target_hold,
        {"target_vol": [0.3, 0.5], "vol_window": [72, 336]},
        "Idea: always hold some, less when the market is stormy.",
        needs_bar_length=True,
    ),
    Family(
        "ratio_reversion",
        ratio_reversion,
        {"window": [168, 720], "z": [1.5, 2.0]},
        "Idea: hold this coin when it is unusually cheap against the other coin.",
        needs_other=True,
    ),
    Family(
        "relative_strength",
        relative_strength,
        {"lookback": [168, 720], "margin": [0.0, 0.03]},
        "Idea: hold this coin only while it beats the other coin.",
        needs_other=True,
    ),
    Family(
        "leader_follow",
        leader_follow,
        {"k": [1, 4], "jump": [0.01, 0.02], "hold": [6]},
        "Idea: when the other coin jumps and this one lags, buy this one.",
        needs_other=True,
    ),
    Family(
        "deep_value",
        deep_value,
        {"gap": [0.2, 0.3], "ma": [2400, 4800]},
        "Idea: buy far below the 100- or 200-day average, sell back at it.",
    ),
]


def family(name: str) -> Family:
    """Look up a strategy type by name, e.g. family('tsmom')."""
    for f in FAMILIES:
        if f.name == name:
            return f
    raise KeyError(name)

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

The three "candidate" strategies at the bottom (trend_vote, calm_trend, squeeze_breakout) are this
project's own combinations of those building blocks. Honest note: none of the pieces is new, and a
new combination is not the same as an edge. They only earn a place in the bot if the lab passes them.
"""

from __future__ import annotations

import math
from collections.abc import Callable
from dataclasses import dataclass
from itertools import product
from typing import Any

REBALANCE_BAND = 0.1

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


@dataclass(frozen=True)
class Family:
    """One type of strategy plus the settings to try for it."""

    name: str
    signal: Signal
    grid: dict[str, list[Any]]
    idea: str
    benchmark: bool = False

    def configs(self, bars_per_year: float) -> list[dict[str, Any]]:
        """Every combination of settings to try, e.g. fast=5 slow=50, fast=5 slow=100, ..."""
        keys = list(self.grid)
        out = []
        for values in product(*(self.grid[k] for k in keys)):
            cfg = dict(zip(keys, values))
            if self.name == "sma_cross" and cfg["fast"] >= cfg["slow"]:
                continue
            if self.name == "vol_trend":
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
]


def family(name: str) -> Family:
    """Look up a strategy type by name, e.g. family('tsmom')."""
    for f in FAMILIES:
        if f.name == name:
            return f
    raise KeyError(name)

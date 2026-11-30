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
]


def family(name: str) -> Family:
    """Look up a strategy type by name, e.g. family('tsmom')."""
    for f in FAMILIES:
        if f.name == name:
            return f
    raise KeyError(name)

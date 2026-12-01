"""Backtesting = replaying past prices to see how a strategy would have done, including fees.

It cannot cheat by peeking ahead: the decision made at one hour is applied to the NEXT hour's price move.
"""

from __future__ import annotations

import math
from dataclasses import dataclass


@dataclass(frozen=True)
class Metrics:
    """Scorecard for one backtest.

    Sharpe = average return divided by how bumpy it was (higher is better; above 1 is good).
    Max drawdown = worst fall from a high point, e.g. -0.25 means it lost 25% from its peak.
    """

    total_return: float  # compounded, net of costs
    gross_return: float  # compounded, before costs
    sharpe: float  # annualised, net
    sharpe_per_bar: float  # not annualised (needed for the deflated Sharpe ratio)
    max_drawdown: float  # most negative peak-to-trough, e.g. -0.25
    trades: int  # number of position changes
    exposure: float  # average fraction of time/capital in the market
    cost_paid: float  # sum of cost fractions
    bars: int
    skew: float
    kurtosis: float  # non-excess (normal = 3)
    round_trips: int = 0  # completed buy-then-sell trades (one still open at the end counts too)
    win_rate: float = 0.0  # fraction of those trades that made money after fees


def bar_returns(closes: list[float]) -> list[float]:
    """r[i] = return from bar i-1 to bar i; r[0] = 0."""
    return [0.0] + [closes[i] / closes[i - 1] - 1 for i in range(1, len(closes))]


def strategy_returns(
    closes: list[float], exposure: list[float], cost_rate: float, start: int = 0, end: int | None = None
) -> tuple[list[float], list[float], int, float, float]:
    """Per-bar net and gross returns for bars start+1..end-1 (positions decided at start..end-2).
    The book starts flat at `start`. Returns (net, gross, trades, cost_paid, avg_exposure)."""
    end = len(closes) if end is None else end
    if len(exposure) != len(closes):
        raise ValueError("exposure and closes must be the same length")
    r = bar_returns(closes)
    net, gross = [], []
    prev, trades, cost_paid, exp_sum = 0.0, 0, 0.0, 0.0
    for i in range(start, end - 1):
        pos = min(1.0, max(0.0, exposure[i]))
        turnover = abs(pos - prev)
        if turnover > 1e-12:
            trades += 1
        cost = turnover * cost_rate
        g = pos * r[i + 1]
        gross.append(g)
        net.append(g - cost)
        cost_paid += cost
        exp_sum += pos
        prev = pos
    n = max(1, end - 1 - start)
    return net, gross, trades, cost_paid, exp_sum / n


def round_trip_returns(
    closes: list[float], exposure: list[float], cost_rate: float, start: int = 0, end: int | None = None
) -> list[float]:
    """The result of every trade, after fees: from the hour it buys to the hour it is back in cash.

    Example: buy, price +3%, +1%, then sell (paying fees both ways) = one trade of about +3.8%.
    A trade still open at the end is counted with its value at that moment.
    Used for the win rate: the share of trades that made money.
    """
    end = len(closes) if end is None else end
    net, _, _, _, _ = strategy_returns(closes, exposure, cost_rate, start, end)
    positions = [min(1.0, max(0.0, exposure[i])) for i in range(start, end - 1)]
    trips: list[float] = []
    growth: float | None = None  # value of 1 dollar put into the current trade, None when in cash
    for pos, r in zip(positions, net):
        if pos > 0:
            growth = (1.0 if growth is None else growth) * (1 + r)
        elif growth is not None:
            trips.append(growth * (1 + r) - 1)  # the selling hour: only the fee is paid
            growth = None
    if growth is not None:
        trips.append(growth - 1)
    return trips


def _moments(xs: list[float]) -> tuple[float, float, float, float]:
    """Average, spread (standard deviation), skew and kurtosis of a list of returns.

    Skew and kurtosis describe how lopsided and how 'fat-tailed' the returns are.
    """
    n = len(xs)
    if n < 2:
        return 0.0, 0.0, 0.0, 3.0
    mean = sum(xs) / n
    var = sum((x - mean) ** 2 for x in xs) / (n - 1)
    sd = math.sqrt(var)
    if sd == 0:
        return mean, 0.0, 0.0, 3.0
    skew = sum(((x - mean) / sd) ** 3 for x in xs) / n
    kurt = sum(((x - mean) / sd) ** 4 for x in xs) / n
    return mean, sd, skew, kurt


def compound(rets: list[float]) -> float:
    """Total growth from a list of returns: 10% then 10% is 21%, not 20%."""
    acc = 1.0
    for x in rets:
        acc *= 1 + x
    return acc - 1


def max_drawdown(rets: list[float]) -> float:
    """Worst drop from a previous high point, as a negative fraction (e.g. -0.3 = -30%)."""
    peak, acc, worst = 1.0, 1.0, 0.0
    for x in rets:
        acc *= 1 + x
        peak = max(peak, acc)
        worst = min(worst, acc / peak - 1)
    return worst


def metrics(
    net: list[float],
    gross: list[float],
    trades: int,
    cost_paid: float,
    exposure: float,
    bars_per_year: float,
    trips: list[float] | None = None,
) -> Metrics:
    """Build the scorecard (Metrics) from a list of returns, a few counts and (optionally) each trade's result."""
    mean, sd, skew, kurt = _moments(net)
    trips = trips or []
    spb = mean / sd if sd > 0 else 0.0
    return Metrics(
        total_return=compound(net),
        gross_return=compound(gross),
        sharpe=spb * math.sqrt(bars_per_year),
        sharpe_per_bar=spb,
        max_drawdown=max_drawdown(net),
        trades=trades,
        exposure=exposure,
        cost_paid=cost_paid,
        bars=len(net),
        skew=skew,
        kurtosis=kurt,
        round_trips=len(trips),
        win_rate=sum(1 for t in trips if t > 0) / len(trips) if trips else 0.0,
    )


def backtest(
    closes: list[float],
    exposure: list[float],
    cost_rate: float,
    bars_per_year: float,
    start: int = 0,
    end: int | None = None,
) -> Metrics:
    """Pretend to run a strategy over past prices and return its scorecard."""
    net, gross, trades, cost, exp = strategy_returns(closes, exposure, cost_rate, start, end)
    trips = round_trip_returns(closes, exposure, cost_rate, start, end)
    return metrics(net, gross, trades, cost, exp, bars_per_year, trips)

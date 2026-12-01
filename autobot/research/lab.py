"""Walk-forward evaluation, a luck check, automatic failure reasons, and a log of every run.

How a strategy family is judged:
1. Split history into an initial training stretch and K later test windows (expanding walk-forward).
2. For each window, pick the family's best parameters using ONLY the data before it.
3. Trade those parameters on the window it has never seen. Stitch the windows together: that
   stitched, out-of-sample (OOS) record is the only thing the verdict is based on.
4. Compare with buy-and-hold over the same OOS period, and run the deflated Sharpe ratio
   (Bailey & Lopez de Prado 2014), which asks whether the result beats what the luckiest of all the
   variations tried would show by chance.
"""

from __future__ import annotations

import hashlib
import json
import math
import sqlite3
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from statistics import NormalDist
from typing import Any

from .backtest import Metrics, backtest, metrics, round_trip_returns, strategy_returns
from .strategies import FAMILIES, Family

LAB_VERSION = "1"  # bump when evaluation logic changes, so old results are not treated as repeats
EULER_GAMMA = 0.5772156649
# Data handed to a strategy by the lab, not settings it chose (so they are left out of reports).
HIDDEN_SETTINGS = ("bars_per_year", "times", "other", "highs", "lows")
N01 = NormalDist()


@dataclass(frozen=True)
class Criteria:
    """The pass rules. A strategy must meet all of them on data it was not tuned on."""

    min_trades: int = 10
    max_drawdown: float = -0.35
    min_deflated_sharpe: float = 0.95
    overfit_ratio: float = 0.5  # OOS Sharpe below this fraction of the in-sample Sharpe = overfit
    train_frac: float = 0.5
    folds: int = 4


REASONS = {
    "loses": "Loses money on unseen data even before fees.",
    "costs": "Makes money before fees but loses after fees and slippage.",
    "overfit": "Overfit: looked good on the data it was tuned on, much worse on unseen data.",
    "few_trades": "Too few trades on unseen data to tell skill from luck.",
    "worse_than_hold": "Worse risk-adjusted return than simply holding over the same period.",
    "drawdown": "Drawdown deeper than the allowed limit.",
    "luck": "Could be luck: does not beat what the best of all variations tried would show by chance.",
}


@dataclass(frozen=True)
class UserBar:
    """Your own minimum for a strategy, on unseen data: e.g. +5% after fees and 40% of trades winning.

    This is shown next to the lab's verdict. It does not replace the luck check: a strategy can clear
    your bar by luck (tsmom made +36% on ETH and still failed the luck check).
    """

    min_return: float = 0.05
    min_win_rate: float = 0.40

    def met(self, m: Metrics) -> bool:
        """True if these results clear the bar."""
        return m.total_return >= self.min_return and m.round_trips > 0 and m.win_rate >= self.min_win_rate


@dataclass
class FamilyResult:
    """The verdict for one strategy type: pass or fail, why, and its numbers."""

    family: str
    idea: str
    verdict: str  # pass | fail | benchmark
    reasons: list[str]
    chosen_params: list[dict[str, Any]]
    is_sharpe: float
    oos: Metrics
    bh_oos: Metrics
    deflated_sharpe: float
    n_trials: int
    skipped: bool = False

    def reason_text(self) -> list[str]:
        """The failure reasons in plain English."""
        return [REASONS[r] for r in self.reasons]


@dataclass
class LabResult:
    """All verdicts from one lab run."""

    data_id: str
    oos_start_ts: int
    results: list[FamilyResult] = field(default_factory=list)

    @property
    def passed(self) -> list[FamilyResult]:
        """Strategies that passed, best first (by Sharpe on unseen data)."""
        return sorted((r for r in self.results if r.verdict == "pass"), key=lambda r: -r.oos.sharpe)


def expected_max_sharpe(n_trials: int, var_sharpe: float) -> float:
    """Expected maximum per-bar Sharpe among n_trials skill-less strategies (BLdP 2014, eq. 1)."""
    if n_trials <= 1 or var_sharpe <= 0:
        return 0.0
    a = N01.inv_cdf(1 - 1 / n_trials)
    b = N01.inv_cdf(1 - 1 / (n_trials * math.e))
    return math.sqrt(var_sharpe) * ((1 - EULER_GAMMA) * a + EULER_GAMMA * b)


def deflated_sharpe(m: Metrics, n_trials: int) -> float:
    """Probability that the true Sharpe exceeds the best-of-N-by-luck benchmark. 0..1.

    The variance of a skill-less strategy's per-bar Sharpe estimate is about 1/T, so the luck benchmark
    is the expected maximum of n_trials such estimates. (Using the spread of the trial Sharpes instead
    over-penalises when some families are genuinely good and others genuinely bad.)
    """
    t = m.bars
    if t < 3:
        return 0.0
    sr = m.sharpe_per_bar
    sr0 = expected_max_sharpe(n_trials, 1 / t)
    denom = 1 - m.skew * sr + (m.kurtosis - 1) / 4 * sr * sr
    if denom <= 0:
        return 0.0
    return N01.cdf((sr - sr0) * math.sqrt(t - 1) / math.sqrt(denom))


def fold_bounds(n: int, c: Criteria) -> list[tuple[int, int]]:
    """Split the history into test windows: the first half is for tuning, the rest into `folds` windows."""
    first = int(n * c.train_frac)
    size = (n - first) // c.folds
    if first < 50 or size < 20:
        raise ValueError(f"not enough data: {n} bars (need roughly {50 + 20 * c.folds * 2}+)")
    bounds = [(first + k * size, first + (k + 1) * size) for k in range(c.folds)]
    bounds[-1] = (bounds[-1][0], n)
    return bounds


def evaluate(
    closes: list[float],
    cost_rate: float,
    bars_per_year: float,
    data_id: str = "adhoc",
    criteria: Criteria | None = None,
    families: list[Family] | None = None,
    times: list[int] | None = None,
    other: list[float] | None = None,
    highs: list[float] | None = None,
    lows: list[float] | None = None,
) -> LabResult:
    """Judge every strategy type on unseen data and give each a pass/fail with reasons.

    Steps: try all settings, pick the best using only earlier data, test on the next window,
    repeat for each window, then apply the pass rules in Criteria.
    `times` (candle start times in ms) lets calendar strategies know the real day of the week.
    `other` (closing prices of a second market at the same times, e.g. BTC when testing ETH) is
    needed by the strategies that compare two markets; without it those strategies are left out.
    `highs` / `lows` (each bar's highest and lowest price) are needed by the strategies that look
    inside a bar (e.g. a long lower wick); without them those strategies are left out too.
    """
    c = criteria or Criteria()
    fams = [
        f
        for f in (families or FAMILIES)
        if (other is not None or not f.needs_other) and (highs is not None or not f.needs_high_low)
    ]
    n = len(closes)
    bounds = fold_bounds(n, c)
    oos_start = bounds[0][0]

    # Every variation of every family counts as a trial for the luck check.
    exposures: dict[str, list[tuple[dict[str, Any], list[float]]]] = {}
    n_trials = 0
    if times is not None and len(times) != n:
        raise ValueError("times and closes must be the same length")
    if other is not None and len(other) != n:
        raise ValueError("the other market's prices and closes must be the same length")
    if (highs is None) != (lows is None) or (
        highs is not None and lows is not None and not len(highs) == len(lows) == n
    ):
        raise ValueError("highs and lows must both be given, the same length as closes")
    for f in fams:
        rows = []
        for cfg in f.configs(bars_per_year):
            if f.needs_bar_length and times is not None:
                cfg = {**cfg, "times": times}
            if f.needs_other:
                cfg = {**cfg, "other": other}
            if f.needs_high_low:
                cfg = {**cfg, "highs": highs, "lows": lows}
            exp = f.signal(closes, cfg)
            rows.append((cfg, exp))
            n_trials += 0 if f.benchmark else 1
        exposures[f.name] = rows
    n_trials = max(1, n_trials)

    bh_exp = [1.0] * n
    bh_oos = backtest(closes, bh_exp, cost_rate, bars_per_year, oos_start, n)
    out = LabResult(data_id=data_id, oos_start_ts=oos_start)

    for f in fams:
        rows = exposures[f.name]
        stitched = [0.0] * n
        chosen: list[dict[str, Any]] = []
        is_sharpes: list[float] = []
        for lo, hi in bounds:
            best = max(rows, key=lambda r: backtest(closes, r[1], cost_rate, bars_per_year, 0, lo).sharpe)
            chosen.append({k: v for k, v in best[0].items() if k not in HIDDEN_SETTINGS})
            is_sharpes.append(backtest(closes, best[1], cost_rate, bars_per_year, 0, lo).sharpe)
            stitched[lo:hi] = best[1][lo:hi]
        net, gross, trades, cost, avg_exp = strategy_returns(closes, stitched, cost_rate, oos_start, n)
        trips = round_trip_returns(closes, stitched, cost_rate, oos_start, n)
        oos = metrics(net, gross, trades, cost, avg_exp, bars_per_year, trips)
        is_sharpe = sum(is_sharpes) / len(is_sharpes)
        dsr = deflated_sharpe(oos, n_trials)

        if f.benchmark:
            out.results.append(FamilyResult(f.name, f.idea, "benchmark", [], chosen, is_sharpe, oos, bh_oos, dsr, 1))
            continue
        reasons: list[str] = []
        if oos.total_return <= 0:
            reasons.append("costs" if oos.gross_return > 0 else "loses")
        if is_sharpe > 0.5 and oos.sharpe < c.overfit_ratio * is_sharpe:
            reasons.append("overfit")
        if oos.trades < c.min_trades:
            reasons.append("few_trades")
        if oos.sharpe <= bh_oos.sharpe:
            reasons.append("worse_than_hold")
        if oos.max_drawdown < c.max_drawdown:
            reasons.append("drawdown")
        if dsr < c.min_deflated_sharpe:
            reasons.append("luck")
        verdict = "fail" if reasons else "pass"
        out.results.append(
            FamilyResult(f.name, f.idea, verdict, reasons, chosen, is_sharpe, oos, bh_oos, dsr, n_trials)
        )
    return out


# ---------------------------------------------------------------------------- run log


SCHEMA = """
CREATE TABLE IF NOT EXISTS runs (
    id INTEGER PRIMARY KEY,
    ts TEXT NOT NULL,
    data_id TEXT NOT NULL,
    family TEXT NOT NULL,
    config_hash TEXT NOT NULL,
    verdict TEXT NOT NULL,
    reasons TEXT NOT NULL,
    chosen_params TEXT NOT NULL,
    is_sharpe REAL NOT NULL,
    oos_sharpe REAL NOT NULL,
    oos_return REAL NOT NULL,
    oos_gross_return REAL NOT NULL,
    oos_max_drawdown REAL NOT NULL,
    oos_trades INTEGER NOT NULL,
    hold_sharpe REAL NOT NULL,
    hold_return REAL NOT NULL,
    deflated_sharpe REAL NOT NULL,
    n_trials INTEGER NOT NULL,
    UNIQUE (data_id, family, config_hash)
);
"""


def config_hash(f: Family, criteria: Criteria, cost_rate: float) -> str:
    """A short fingerprint of how a strategy was tested, so identical repeat runs can be skipped."""
    blob = json.dumps(
        {"v": LAB_VERSION, "grid": f.grid, "criteria": asdict(criteria), "cost": round(cost_rate, 8)}, sort_keys=True
    )
    return hashlib.sha256(blob.encode()).hexdigest()[:16]


class RunLog:
    """The lab's memory: every run, pass or fail, saved in data/research/runs.sqlite3."""

    def __init__(self, path: Path | str) -> None:
        """Open (or create) the run log file."""
        p = Path(path)
        if str(p) != ":memory:":
            p.parent.mkdir(parents=True, exist_ok=True)
        self.conn = sqlite3.connect(str(p))
        self.conn.row_factory = sqlite3.Row
        self.conn.executescript(SCHEMA)

    def close(self) -> None:
        """Close the run log file."""
        self.conn.close()

    def seen(self, data_id: str, family: str, chash: str) -> bool:
        """True if this exact test was already run on this exact data."""
        row = self.conn.execute(
            "SELECT 1 FROM runs WHERE data_id=? AND family=? AND config_hash=?", (data_id, family, chash)
        ).fetchone()
        return row is not None

    def record(self, r: FamilyResult, data_id: str, chash: str) -> None:
        """Save one strategy's verdict and numbers."""
        self.conn.execute(
            "INSERT OR REPLACE INTO runs (ts, data_id, family, config_hash, verdict, reasons, chosen_params, "
            "is_sharpe, oos_sharpe, oos_return, oos_gross_return, oos_max_drawdown, oos_trades, hold_sharpe, "
            "hold_return, deflated_sharpe, n_trials) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                datetime.now(timezone.utc).isoformat(timespec="seconds"),
                data_id,
                r.family,
                chash,
                r.verdict,
                json.dumps(r.reasons),
                json.dumps(r.chosen_params),
                r.is_sharpe,
                r.oos.sharpe,
                r.oos.total_return,
                r.oos.gross_return,
                r.oos.max_drawdown,
                r.oos.trades,
                r.bh_oos.sharpe,
                r.bh_oos.total_return,
                r.deflated_sharpe,
                r.n_trials,
            ),
        )
        self.conn.commit()

    def rows(self) -> list[dict[str, Any]]:
        """Every saved run, oldest first."""
        return [dict(r) for r in self.conn.execute("SELECT * FROM runs ORDER BY id")]

    def lessons(self) -> dict[str, dict[str, Any]]:
        """Per family: how often it was tested, passed, and why it failed. A family that failed at least
        3 times for the same main reason, and never passed, is marked retired."""
        out: dict[str, dict[str, Any]] = {}
        for r in self.rows():
            if r["verdict"] == "benchmark":
                continue
            d = out.setdefault(r["family"], {"runs": 0, "passes": 0, "reasons": {}, "retired": False})
            d["runs"] += 1
            d["passes"] += r["verdict"] == "pass"
            for reason in json.loads(r["reasons"]):
                d["reasons"][reason] = d["reasons"].get(reason, 0) + 1
        for d in out.values():
            top = max(d["reasons"].values(), default=0)
            d["retired"] = d["passes"] == 0 and d["runs"] >= 3 and top >= 3
        return out


def run_and_log(
    log: RunLog,
    closes: list[float],
    cost_rate: float,
    bars_per_year: float,
    data_id: str,
    criteria: Criteria | None = None,
    force: bool = False,
    families: list[Family] | None = None,
    times: list[int] | None = None,
    other: list[float] | None = None,
    highs: list[float] | None = None,
    lows: list[float] | None = None,
) -> LabResult:
    """Evaluate the families (all of them unless a shortlist is given), log each result,
    and mark ones already tested on the same data as skipped."""
    c = criteria or Criteria()
    result = evaluate(closes, cost_rate, bars_per_year, data_id, c, families, times, other, highs, lows)
    for r in result.results:
        chash = config_hash(next(f for f in FAMILIES if f.name == r.family), c, cost_rate)
        if not force and log.seen(data_id, r.family, chash):
            r.skipped = True
            continue
        log.record(r, data_id, chash)
    return result


def bar_text(r: FamilyResult, bar: UserBar | None) -> str:
    """'yes' or 'no' for whether one strategy cleared your bar ('-' for the benchmark or with no bar)."""
    if bar is None or r.verdict == "benchmark":
        return "-"
    return "yes" if bar.met(r.oos) else "no"


def bar_summary(result: LabResult, bar: UserBar) -> str:
    """One paragraph: which strategies cleared your bar, and whether they also passed the luck check."""
    goal = f"at least {bar.min_return * 100:.0f}% after fees and {bar.min_win_rate * 100:.0f}% winning trades"
    hits = [r for r in result.results if r.verdict != "benchmark" and bar.met(r.oos)]
    if not hits:
        return f"**Your bar** ({goal}, on unseen data): no strategy cleared it."
    names = ", ".join(
        f"`{r.family}` ({r.oos.total_return * 100:+.1f}%, {r.oos.win_rate * 100:.0f}% wins, "
        f"{'passed' if r.verdict == 'pass' else 'FAILED'} the lab)"
        for r in sorted(hits, key=lambda r: -r.oos.total_return)
    )
    return (
        f"**Your bar** ({goal}, on unseen data) was cleared by: {names}. "
        "Clearing it without passing the lab (luck check, drawdown, beating holding) is not evidence of an edge."
    )


def settings_text(params: dict[str, Any]) -> str:
    """Show a strategy's settings briefly, e.g. {'lookback': 168, 'er_min': 0.2} -> 'lookback=168 er_min=0.2'."""
    return " ".join(f"{k}={v}" for k, v in params.items()) or "-"


def report(result: LabResult, lessons: dict[str, dict[str, Any]], cost_rate: float, bar: UserBar | None = None) -> str:
    """Write the human-readable report (Markdown) with the recommendation, a results table and lessons.

    With `bar`, it also says which strategies cleared your own minimum (return and win rate).
    """
    lines = ["# Strategy lab report", ""]
    lines.append(f"Data: `{result.data_id}`. Costs per trade side: {cost_rate * 100:.3f}% (fee + slippage).")
    lines.append("All numbers below are on data each strategy was NOT tuned on (walk-forward).")
    lines.append("")
    passed = result.passed
    if passed:
        best = passed[0]
        lines.append(
            f"**Recommendation:** `{best.family}` passed every check "
            f"(Sharpe {best.oos.sharpe:.2f} vs {best.bh_oos.sharpe:.2f} for holding). "
            "Run it in paper mode first; do not go live on a backtest alone."
        )
    else:
        lines.append(
            "**Recommendation:** no strategy passed. Do not trade any of them. Keep the bot in paper mode; "
            "holding or staying flat beat every tested strategy once fees and luck are accounted for."
        )
    if bar is not None:
        lines += ["", bar_summary(result, bar)]
    lines += [
        "",
        (
            "| Strategy | Verdict | Sharpe | Return | Before fees | Max DD | Trades | Win rate | Your bar "
            "| Luck check | Settings picked last | Why it failed |"
        ),
        "| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |",
    ]
    for r in sorted(result.results, key=lambda r: (r.verdict != "pass", r.verdict != "benchmark", -r.oos.total_return)):
        why = "; ".join(r.reason_text()) or ("(benchmark)" if r.verdict == "benchmark" else "-")
        luck = "-" if r.verdict == "benchmark" else f"{r.deflated_sharpe:.2f}"
        picked = settings_text(r.chosen_params[-1]) if r.chosen_params else "-"
        lines.append(
            f"| {r.family} | {r.verdict}{' (already logged)' if r.skipped else ''} | {r.oos.sharpe:.2f} | "
            f"{r.oos.total_return * 100:.1f}% | {r.oos.gross_return * 100:.1f}% | {r.oos.max_drawdown * 100:.1f}% | "
            f"{r.oos.round_trips} | {r.oos.win_rate * 100:.0f}% | {bar_text(r, bar)} | {luck} | {picked} | {why} |"
        )
    lines += ["", "## Lessons from every run so far", ""]
    if not lessons:
        lines.append("No runs logged yet.")
    for name, d in sorted(lessons.items()):
        reasons = ", ".join(f"{REASONS[k].split(':')[0].rstrip('.')} x{v}" for k, v in sorted(d["reasons"].items()))
        status = " **Retired** (keeps failing for the same reason)." if d["retired"] else ""
        lines.append(f"- `{name}`: {d['passes']}/{d['runs']} runs passed. {reasons or 'No failures.'}{status}")
    lines += [
        "",
        (
            "Luck check = deflated Sharpe ratio; 0.95 or higher is required. "
            f"{result.results[-1].n_trials if result.results else 0} variations were tried in total."
        ),
    ]
    return "\n".join(lines) + "\n"

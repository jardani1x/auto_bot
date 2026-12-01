"""Strategy lab tests. Each scenario plants a known answer and checks the lab finds it."""

from __future__ import annotations

import json
import math
import os
import random
import subprocess
import sys
from pathlib import Path

import pytest

from autobot.research.backtest import backtest, strategy_returns
from autobot.research.data import Candle, load_csv, parse_okx_candles, save_csv
from autobot.research.lab import RunLog, deflated_sharpe, evaluate, expected_max_sharpe, report, run_and_log
from autobot.research.strategies import FAMILIES, family

HOURLY = 8760.0
COST = 0.0012  # OKX 0.1% taker + 2 bps slippage


def trending(n=6000, seed=1):
    """Alternating up/down trends of 300 bars: holding goes nowhere, trend following should win."""
    rng, c, drift = random.Random(seed), [3000.0], 0.0
    for i in range(n - 1):
        if i % 300 == 0:
            drift = rng.choice([0.002, -0.002])
        c.append(c[-1] * math.exp(drift + rng.gauss(0, 0.004)))
    return c


def random_walk(n=6000, seed=2):
    """No edge exists. Every strategy must fail."""
    rng, c = random.Random(seed), [3000.0]
    for _ in range(n - 1):
        c.append(c[-1] * math.exp(rng.gauss(0, 0.006)))
    return c


def trend_then_noise(n=6000, seed=3):
    """Trends only in the first half: anything tuned there and judged on the second half is overfit."""
    rng, c, drift = random.Random(seed), [3000.0], 0.0
    for i in range(n - 1):
        if i % 300 == 0:
            drift = rng.choice([0.002, -0.002]) if i < n // 2 else 0.0
        c.append(c[-1] * math.exp(drift + rng.gauss(0, 0.004)))
    return c


def mean_reverting(n=6000, seed=4):
    rng, x, c = random.Random(seed), 0.0, []
    for _ in range(n):
        x = 0.97 * x + rng.gauss(0, 0.004)
        c.append(3000 * math.exp(x))
    return c


def by_name(result):
    return {r.family: r for r in result.results}


# --- backtester ---------------------------------------------------------------


def test_backtest_by_hand():
    closes = [100.0, 110.0, 99.0]
    # Long for the 100->110 bar, flat for 110->99. Cost 1% per unit turnover.
    net, gross, trades, cost, _ = strategy_returns(closes, [1.0, 0.0, 0.0], 0.01)
    assert gross == pytest.approx([0.10, 0.0])
    assert net == pytest.approx([0.10 - 0.01, -0.01])
    assert trades == 2 and cost == pytest.approx(0.02)


@pytest.mark.parametrize("fam", [f for f in FAMILIES if not f.benchmark], ids=lambda f: f.name)
def test_no_strategy_can_see_the_future(fam):
    """Changing future prices must not change any past decision."""
    closes = trending(1500)
    altered = closes[:1000] + [c * 3 for c in closes[1000:]]
    for cfg in fam.configs(HOURLY):
        a, b = fam.signal(closes, cfg), fam.signal(altered, cfg)
        assert a[:1000] == b[:1000], cfg


def test_exposure_stays_between_0_and_1():
    closes = random_walk(3000)
    for fam in FAMILIES:
        for cfg in fam.configs(HOURLY):
            assert all(0.0 <= x <= 1.0 for x in fam.signal(closes, cfg))


# --- luck check -----------------------------------------------------------------


def test_luck_benchmark_grows_with_trials():
    assert expected_max_sharpe(1, 0.01) == 0
    assert expected_max_sharpe(100, 0.01) > expected_max_sharpe(10, 0.01) > 0


def test_deflated_sharpe_penalises_many_trials():
    m = backtest(trending(), family("tsmom").signal(trending(), {"lookback": 168}), COST, HOURLY)
    assert deflated_sharpe(m, 1) >= deflated_sharpe(m, 1000)


# --- planted answers -------------------------------------------------------------


def test_trend_following_found_on_trending_data():
    r = by_name(evaluate(trending(), COST, HOURLY))
    assert r["tsmom"].verdict == "pass"
    assert r["donchian"].verdict == "pass"
    assert r["mean_reversion"].verdict == "fail"
    assert r["buy_and_hold"].verdict == "benchmark"


def test_nothing_passes_on_a_random_walk():
    result = evaluate(random_walk(), COST, HOURLY)
    assert result.passed == []
    for f in result.results:
        if f.verdict == "fail":
            assert f.reasons, f.family
    assert "no strategy passed" in report(result, {}, COST)


def test_overfit_detected_when_the_edge_disappears():
    r = by_name(evaluate(trend_then_noise(), COST, HOURLY))
    for name in ("tsmom", "donchian", "sma_cross", "vol_trend"):
        assert r[name].verdict == "fail" and "overfit" in r[name].reasons, name


def test_cost_failure_is_named_as_such():
    fams = [family("buy_and_hold"), family("mean_reversion")]
    free = by_name(evaluate(mean_reverting(), 0.0, HOURLY, families=fams))["mean_reversion"]
    dear = by_name(evaluate(mean_reverting(), 0.01, HOURLY, families=fams))["mean_reversion"]
    assert free.verdict == "pass"
    assert dear.verdict == "fail" and "costs" in dear.reasons and dear.oos.gross_return > 0


def test_too_little_data_refused():
    with pytest.raises(ValueError, match="not enough data"):
        evaluate(random_walk(100), COST, HOURLY)


# --- run log and lessons ------------------------------------------------------------


def test_run_log_skips_repeats_and_learns(tmp_path):
    log = RunLog(tmp_path / "runs.sqlite3")
    closes = random_walk()
    first = run_and_log(log, closes, COST, HOURLY, "rw-1")
    assert not any(r.skipped for r in first.results)
    again = run_and_log(log, closes, COST, HOURLY, "rw-1")
    assert all(r.skipped for r in again.results)
    assert len(log.rows()) == len(FAMILIES)
    for i in (2, 3):
        run_and_log(log, random_walk(seed=10 + i), COST, HOURLY, f"rw-{i}")
    lessons = log.lessons()
    assert "buy_and_hold" not in lessons
    assert all(d["runs"] == 3 and d["passes"] == 0 for d in lessons.values())
    assert any(d["retired"] for d in lessons.values())
    row = log.rows()[1]
    assert json.loads(row["reasons"]) and json.loads(row["chosen_params"])
    log.close()


# --- data -------------------------------------------------------------------------------


def test_parse_okx_candles_newest_first_and_drops_unconfirmed():
    payload = {
        "code": "0",
        "msg": "",
        "data": [
            ["3000", "10", "11", "9", "10.5", "1", "1", "1", "0"],  # still forming: dropped
            ["2000", "9", "10", "8", "9.5", "1", "1", "1", "1"],
            ["1000", "8", "9", "7", "8.5", "1", "1", "1", "1"],
            ["bad"],
        ],
    }
    got = parse_okx_candles(payload)
    assert [c.ts for c in got] == [2000, 1000]


def test_csv_round_trip_sorts_and_dedupes(tmp_path):
    p = tmp_path / "c.csv"
    save_csv([Candle(2, 1, 1, 1, 2.0), Candle(1, 1, 1, 1, 1.0), Candle(2, 1, 1, 1, 2.0)], p)
    assert [c.ts for c in load_csv(p)] == [1, 2]


def test_research_cli_end_to_end(tmp_path):
    csv = tmp_path / "rw.csv"
    closes = random_walk(3000)
    save_csv([Candle(i * 3_600_000, c, c, c, c) for i, c in enumerate(closes)], csv)
    repo = Path(__file__).resolve().parents[1]
    env = {**os.environ, "PYTHONPATH": str(repo)}
    r = subprocess.run(
        [sys.executable, "-m", "autobot", "research", "run", "--csv", str(csv)],
        cwd=tmp_path,
        env=env,
        capture_output=True,
        text=True,
        timeout=300,
        check=False,
    )
    assert r.returncode == 0, r.stderr
    assert "Strategy lab report" in r.stdout
    assert (tmp_path / "data" / "research" / "report-ETH-USDT.md").is_file()
    r2 = subprocess.run(
        [sys.executable, "-m", "autobot", "research", "lessons"],
        cwd=tmp_path,
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    assert r2.returncode == 0 and "passed" in r2.stdout


@pytest.mark.parametrize("seed", [101, 102, 103, 104, 105])
def test_no_false_passes_across_random_walks(seed):
    """Over 20 random walks (100 strategy verdicts) during development there were 0 false passes; keep 5 here."""
    assert evaluate(random_walk(seed=seed), COST, HOURLY).passed == []


# --- the three candidate strategies ------------------------------------------


def test_efficiency_ratio_by_hand():
    """Straight line = 1, there-and-back = 0, half the path wasted = 0.5."""
    from autobot.research.strategies import efficiency_ratio

    assert efficiency_ratio([1.0, 2.0, 3.0], 2) == [None, None, 1.0]
    assert efficiency_ratio([1.0, 2.0, 1.0], 2)[2] == 0.0
    assert efficiency_ratio([1.0, 3.0, 2.0, 3.0], 3)[3] == pytest.approx(2 / 4)


def test_trend_vote_holds_the_fraction_of_lookbacks_saying_up():
    """Rising prices: every lookback says up once it has enough history."""
    closes = [100.0 + i for i in range(50)]
    exp = family("trend_vote").signal(closes, {"horizons": [5, 10, 20, 40]})
    assert exp[3] == 0.0  # no lookback has enough history yet
    assert exp[7] == 0.25  # only the 5-bar lookback can vote
    assert exp[49] == 1.0


def test_calm_trend_sits_out_a_choppy_rise():
    """Same net rise, but one path is clean and one zig-zags: only the clean one is held."""
    clean = [100.0 + i for i in range(30)]
    choppy = [100.0 + i + (8.0 if i % 2 else 0.0) for i in range(30)]
    p = {"lookback": 10, "er_min": 0.3}
    assert family("calm_trend").signal(clean, p)[-1] == 1.0
    assert choppy[-1] > choppy[-11]  # momentum alone would hold it
    assert family("calm_trend").signal(choppy, p)[-1] == 0.0


def test_squeeze_breakout_needs_a_quiet_spell_first():
    """A breakout after a calm stretch is bought; the same breakout after a wild stretch is not."""
    rng = random.Random(7)
    wild = [100.0 * math.exp(rng.gauss(0, 0.02)) for _ in range(80)]
    calm = wild[:60] + [100.0 * (1 + 0.0005 * ((-1) ** i)) for i in range(20)]
    p = {"n": 10, "squeeze": 0.6}
    calm_exp = family("squeeze_breakout").signal(calm + [130.0], p)
    wild_exp = family("squeeze_breakout").signal(wild + [130.0], p)
    assert calm_exp[-1] == 1.0
    assert wild_exp[-1] == 0.0


def trend_and_chop(n=6000, seed=5):
    """Clean trends mixed with wild sideways spells: built to reward a strategy that sits out the chop."""
    rng, c, mode = random.Random(seed), [3000.0], "chop"
    for i in range(n - 1):
        if i % 300 == 0:
            mode = rng.choice(["up", "down", "chop"])
        if mode == "chop":
            c.append(c[-1] * math.exp(rng.gauss(0, 0.012)))
        else:
            c.append(c[-1] * math.exp((0.002 if mode == "up" else -0.002) + rng.gauss(0, 0.004)))
    return c


def test_calm_trend_passes_where_chop_filter_should_help():
    """Sanity check of the design, not proof of an edge: this market was built to suit it."""
    res = by_name(evaluate(trend_and_chop(), COST, HOURLY))
    assert res["calm_trend"].verdict == "pass", res["calm_trend"].reasons
    assert res["calm_trend"].oos.sharpe > res["tsmom"].oos.sharpe


# --- shortlist, other markets, held-back history ---------------------------------


def run_cli(tmp_path, *args):
    """Run `python -m autobot research ...` in tmp_path and return the finished process."""
    repo = Path(__file__).resolve().parents[1]
    return subprocess.run(
        [sys.executable, "-m", "autobot", "research", *args],
        cwd=tmp_path,
        env={**os.environ, "PYTHONPATH": str(repo)},
        capture_output=True,
        text=True,
        timeout=300,
        check=False,
    )


def test_cli_shortlist_market_and_drop_last_days(tmp_path):
    csv = tmp_path / "btc.csv"
    closes = trending(3000)
    save_csv([Candle(i * 3_600_000, c, c, c, c) for i, c in enumerate(closes)], csv)
    r = run_cli(
        tmp_path, "run", "--csv", str(csv), "--inst", "btc-usdt", "--only", "calm_trend,tsmom", "--drop-last-days", "25"
    )
    assert r.returncode == 0, r.stderr
    assert f"({3000 - 25 * 24} bars)" in r.stdout  # the last 25 days were left out
    assert "| calm_trend |" in r.stdout and "| tsmom |" in r.stdout and "| buy_and_hold |" in r.stdout
    assert "| donchian |" not in r.stdout  # not on the shortlist
    assert "Settings picked last" in r.stdout and "lookback=" in r.stdout
    assert "only=calm_trend,tsmom" in r.stdout and "BTC-USDT" in r.stdout
    assert "14 variations were tried" in r.stdout  # 9 calm_trend + 5 tsmom: the luck check counts only these
    assert (tmp_path / "data" / "research" / "report-BTC-USDT.md").is_file()


def test_cli_rejects_unknown_strategy_and_bad_market(tmp_path):
    r = run_cli(tmp_path, "run", "--only", "calm_trend,magic")
    assert r.returncode == 2 and "unknown strategy magic" in r.stderr
    r = run_cli(tmp_path, "run", "--inst", "BTC/USDT;")
    assert r.returncode == 2 and "--inst" in r.stderr


# --- non-trend candidates ----------------------------------------------------------------

MONDAY_2024 = 1_704_067_200_000  # 2024-01-01 00:00 UTC was a Monday
HOUR_MS = 3_600_000


def test_weekday_of_by_hand():
    from autobot.research.strategies import weekday_of

    assert weekday_of(0) == 3  # 1970-01-01 was a Thursday
    assert weekday_of(MONDAY_2024) == 0
    assert weekday_of(MONDAY_2024 + 6 * 86_400_000 + 23 * HOUR_MS) == 6  # Sunday 23:00


def monday_drift(n=24 * 7 * 160, seed=5):
    """Prices that rise only on Mondays (UTC) and are pure noise on other days. Returns (closes, times)."""
    from autobot.research.strategies import weekday_of

    rng, times, c = random.Random(seed), [MONDAY_2024 + i * HOUR_MS for i in range(n)], [3000.0]
    for i in range(1, n):
        drift = 0.0006 if weekday_of(times[i]) == 0 else 0.0
        c.append(c[-1] * math.exp(drift + rng.gauss(0, 0.003)))
    return c, times


def test_weekday_season_learns_the_good_day_from_past_data_only():
    from autobot.research.strategies import weekday_of, weekday_season

    closes, times = monday_drift()
    exp = weekday_season(closes, {"weeks": 26, "t_min": 2.0, "bars_per_year": HOURLY, "times": times})
    assert exp[: 24 * 7 * 26 - 1] == [0.0] * (24 * 7 * 26 - 1)  # waits for 26 weeks of history
    late = range(24 * 7 * 60, len(closes) - 1)
    on_monday = [exp[i] for i in late if weekday_of(times[i + 1]) == 0]
    assert sum(on_monday) / len(on_monday) > 0.95  # holds through Mondays...
    assert sum(exp[i] for i in late) / len(late) < 0.2  # ...and is flat on most other days (Monday = 1/7)


def test_lab_finds_a_planted_weekday_effect_and_uses_real_times():
    closes, times = monday_drift()
    fams = [family("buy_and_hold"), family("weekday_season")]
    r = by_name(evaluate(closes, COST, HOURLY, families=fams, times=times))["weekday_season"]
    assert r.verdict == "pass", r.reasons
    assert all("times" not in p and "bars_per_year" not in p for p in r.chosen_params)
    # Same prices but told the data starts on a Wednesday: the "Monday" rises now fall on Wednesdays,
    # which still works, proving the real times are what the strategy uses.
    shifted = [t + 2 * 86_400_000 for t in times]
    r2 = by_name(evaluate(closes, COST, HOURLY, families=fams, times=shifted))["weekday_season"]
    assert r2.verdict == "pass"
    with pytest.raises(ValueError, match="same length"):
        evaluate(closes, COST, HOURLY, families=fams, times=times[:-1])


def test_rolling_max_by_hand():
    from autobot.research.strategies import rolling_max

    assert rolling_max([1, 3, 2, 5, 4, 1, 0], 3) == [1, 3, 3, 5, 5, 5, 4]


def test_crash_rebound_buys_after_the_fall_and_sells_after_hold_bars():
    from autobot.research.strategies import crash_rebound

    closes = [100.0] * 10 + [95.0, 89.0, 88.0, 90.0, 92.0, 93.0, 94.0, 95.0]
    exp = crash_rebound(closes, {"look": 5, "drop": 0.1, "hold": 3})
    assert exp[10] == 0.0  # only -5%
    assert exp[11:14] == [1.0, 1.0, 1.0]  # -11%: bought, held 3 bars
    assert exp[14] == 0.0  # sold after 3 bars even though still below the old high


def test_vol_regime_steps_aside_in_a_storm():
    from autobot.research.strategies import vol_regime

    rng, c = random.Random(9), [3000.0]
    for i in range(3000):
        c.append(c[-1] * math.exp(rng.gauss(0, 0.02 if 2000 <= i < 2200 else 0.003)))
    exp = vol_regime(c, {"short": 24, "calm": 1.0})
    assert sum(exp[1900:1999]) == 99  # calm: in
    assert sum(exp[2050:2200]) == 0  # storm: out


def test_chop_reversion_trades_a_choppy_market_and_skips_a_trend():
    from autobot.research.strategies import chop_reversion

    fams = [family("buy_and_hold"), family("chop_reversion")]
    # 12000 bars: with 6000 there are too few trades for the luck check, even with no fees.
    free = by_name(evaluate(mean_reverting(12000), 0.0, HOURLY, families=fams))["chop_reversion"]
    assert free.verdict == "pass", free.reasons
    up = [3000 * math.exp(0.001 * i) for i in range(2000)]  # a straight line: never choppy
    assert sum(chop_reversion(up, {"n": 72, "er_max": 0.2, "z": 1.5})) == 0

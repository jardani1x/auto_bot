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


def high_low(closes, seed=6):
    """Made-up hourly highs and lows around each close (the high is never below the close, nor the low above)."""
    rng = random.Random(seed)
    return (
        [c * (1 + abs(rng.gauss(0, 0.003))) for c in closes],
        [c * (1 - abs(rng.gauss(0, 0.003))) for c in closes],
    )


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
    """Changing future prices (of this market AND the other one) must not change any past decision."""
    n = 10000 if fam.name == "near_year_high" else 6000  # near_year_high needs a full year first
    cut = n - 1000
    closes, other = trending(n), trending(n, seed=7)
    altered = closes[:cut] + [c * 3 for c in closes[cut:]]
    other_altered = other[:cut] + [c * 0.3 for c in other[cut:]]
    hl = high_low(closes)
    hl_altered = (hl[0][:cut] + [h * 3.5 for h in hl[0][cut:]], hl[1][:cut] + [lo * 2 for lo in hl[1][cut:]])
    for cfg in fam.configs(HOURLY):
        a = fam.signal(closes, {**cfg, "other": other, "highs": hl[0], "lows": hl[1]})
        b = fam.signal(altered, {**cfg, "other": other_altered, "highs": hl_altered[0], "lows": hl_altered[1]})
        assert a[:cut] == b[:cut], cfg


def test_exposure_stays_between_0_and_1():
    closes, other = random_walk(10000), random_walk(10000, seed=8)
    high, low = high_low(closes)
    for fam in FAMILIES:
        for cfg in fam.configs(HOURLY):
            exp = fam.signal(closes, {**cfg, "other": other, "highs": high, "lows": low})
            assert len(exp) == len(closes) and all(0.0 <= x <= 1.0 for x in exp), fam.name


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
    # no second market and no highs/lows given, so those strategies are left out
    assert len(log.rows()) == len([f for f in FAMILIES if not f.needs_other and not f.needs_high_low])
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


# --- round 3: win rate, your bar, second market, ten more ideas ------------------------------


def test_round_trips_and_win_rate_by_hand():
    from autobot.research.backtest import round_trip_returns

    closes = [100, 103, 104.03, 100, 90, 99, 99, 95, 90]
    exposure = [1, 1, 0, 0, 1, 0, 1, 1, 1]  # three trades: +4.03%, +10%, and one still open at the end
    trips = round_trip_returns(closes, exposure, 0.0)
    assert trips == pytest.approx([0.0403, 0.10, 90 / 99 - 1])
    m = backtest(closes, exposure, 0.0, HOURLY)
    assert m.round_trips == 3 and m.win_rate == pytest.approx(2 / 3)
    # The backtester subtracts the fee from the buying hour's and the selling hour's return.
    assert round_trip_returns(closes, exposure, 0.01)[0] == pytest.approx((1 + 0.03 - 0.01) * 1.01 * (1 - 0.01) - 1)


def test_user_bar_in_report_and_never_on_a_random_walk():
    from autobot.research.lab import UserBar

    closes, other = random_walk(seed=21), random_walk(seed=22)
    result = evaluate(closes, COST, HOURLY, other=other)
    assert {"ratio_reversion", "relative_strength", "leader_follow"} <= {r.family for r in result.results}
    assert result.passed == []
    text = report(result, {}, COST, UserBar(0.05, 0.40))
    assert "| Win rate | Your bar |" in text and "**Your bar** (at least 5% after fees and 40% winning trades" in text
    with pytest.raises(ValueError, match="same length"):
        evaluate(closes, COST, HOURLY, other=other[:-1])


def test_user_bar_needs_both_return_and_win_rate():
    from autobot.research.backtest import Metrics
    from autobot.research.lab import UserBar

    def m(ret, wins, trips=10):
        return Metrics(ret, ret, 1, 1, -0.1, 20, 0.5, 0, 100, 0, 3, trips, wins)

    bar = UserBar(0.05, 0.40)
    assert bar.met(m(0.06, 0.45))
    assert not bar.met(m(0.04, 0.90))  # wins often but not enough profit
    assert not bar.met(m(0.30, 0.30))  # big profit from a few lucky trades
    assert not bar.met(m(0.30, 0.0, trips=0))


def test_month_turn_holds_only_around_the_month_end():
    from autobot.research.strategies import month_turn

    jan_1_2024 = MONDAY_2024
    times = [jan_1_2024 + i * HOUR_MS for i in range(24 * 40)]  # 1 Jan to 9 Feb
    exp = month_turn([1.0] * len(times), {"before": 2, "after": 1, "bars_per_year": HOURLY, "times": times})
    # exp[i] is the decision for the NEXT hour, so index 24*d - 1 decides the first hour of day d+1.
    assert exp[0] == 1.0  # 1 Jan: first day of the month
    assert exp[24 * 5] == 0.0  # 6 Jan: middle
    assert exp[24 * 29 - 2] == 0.0  # the last hour of 29 Jan: out
    assert exp[24 * 29 - 1] == 1.0  # the first hour of 30 Jan: in (30 and 31 are the last 2 days)
    assert exp[24 * 31 - 1] == 1.0 and exp[24 * 32 - 1] == 0.0  # 1 Feb in, 2 Feb out


def test_rsi_by_hand():
    from autobot.research.strategies import rsi

    up = rsi([float(i) for i in range(1, 20)], 5)
    assert up[:5] == [None] * 5 and up[5] == 100.0
    zigzag = rsi([10.0, 11.0, 10.0, 11.0, 10.0, 11.0, 10.0], 4)
    assert zigzag[4] == pytest.approx(50.0)


def test_shock_reversal_and_trailing_stop_by_hand():
    from autobot.research.strategies import shock_reversal, trailing_stop_hold

    rng, c = random.Random(4), [100.0]
    for _ in range(300):
        c.append(c[-1] * math.exp(rng.gauss(0, 0.002)))
    c += [c[-1] * 0.95] + [c[-1] * 0.95] * 10  # a -5% hour, about 25 times the usual move
    exp = shock_reversal(c, {"k": 4, "hold": 3})
    assert exp[300] == 0.0 and exp[301:304] == [1.0, 1.0, 1.0] and exp[304] == 0.0

    prices = [100, 120, 110, 101, 100, 105, 106, 107]
    assert trailing_stop_hold(prices, {"stop": 0.15, "cooldown": 2}) == [1, 1, 1, 0, 0, 1, 1, 1]


def test_ratio_reversion_finds_a_closing_gap():
    rng = random.Random(41)
    a, b, walk, gap = [], [], 0.0, 0.0
    for _ in range(8000):
        # Small shared market moves: holding one coin still carries them (spot cannot hedge), and with
        # big ones the gap's profit drowns in noise. Seen in development: 78% wins but failed the luck check.
        walk += rng.gauss(0, 0.001)
        gap = 0.97 * gap + rng.gauss(0, 0.004)  # the gap between the coins keeps closing
        a.append(3000 * math.exp(walk + gap))
        b.append(3000 * math.exp(walk))
    fams = [family("buy_and_hold"), family("ratio_reversion")]
    r = by_name(evaluate(a, 0.0, HOURLY, families=fams, other=b))["ratio_reversion"]
    assert r.verdict == "pass", r.reasons
    assert r.oos.win_rate > 0.5


def test_leader_follow_catches_a_lagging_coin():
    rng = random.Random(42)
    moves = [rng.gauss(0, 0.006) for _ in range(8000)]
    leader, follower = [3000.0], [3000.0]
    for i in range(1, 8000):
        leader.append(leader[-1] * math.exp(moves[i]))
        follower.append(follower[-1] * math.exp(moves[i - 3] if i >= 3 else 0.0))  # 3 hours late
    fams = [family("buy_and_hold"), family("leader_follow")]
    r = by_name(evaluate(follower, 0.0, HOURLY, families=fams, other=leader))["leader_follow"]
    assert r.verdict == "pass", r.reasons


def test_cli_compares_two_markets_and_shows_your_bar(tmp_path):
    for name, seed in (("ETH-USDT", 51), ("BTC-USDT", 52)):
        closes = random_walk(3000, seed=seed)
        rows = [Candle(i * 3_600_000, c, c, c, c) for i, c in enumerate(closes)]
        if name == "BTC-USDT":
            rows = rows[:-5]  # BTC is missing the last 5 hours: they must be dropped from ETH too
        save_csv(rows, tmp_path / "data" / "research" / f"okx-{name}-1H.csv")
    r = run_cli(tmp_path, "run", "--inst", "ETH-USDT", "--other", "BTC-USDT", "--only", "ratio_reversion,deep_value")
    assert r.returncode == 0, r.stderr
    assert "(2995 bars)" in r.stdout and "other=BTC-USDT" in r.stdout
    assert "| ratio_reversion |" in r.stdout and "| Win rate | Your bar |" in r.stdout
    assert "at least 5% after fees and 40% winning trades" in r.stdout
    r = run_cli(tmp_path, "run", "--inst", "ETH-USDT", "--other", "eth-usdt")
    assert r.returncode == 2 and "different market" in r.stderr


# --- round 4 ----------------------------------------------------------------------------------


def test_hold_for_and_round_level_by_hand():
    from autobot.research.strategies import hold_for, round_level

    assert hold_for([False, True, True, False, False, True, False], 2) == [0, 1, 1, 0, 0, 1, 1]
    assert round_level(96_464.9) == 2000 and round_level(3701.88) == 100 and round_level(150.0) == 5
    assert round_level(16_955.0) == 500  # always between 2% and 5% of the price


def test_rolling_skew_and_autocorr_by_hand():
    from autobot.research.strategies import rolling_autocorr, rolling_skew

    assert rolling_skew([0.0, 0.0, 0.0, -9.0], 4)[-1] < -1  # one big drop = negative skew
    assert rolling_skew([0.0, 0.0, 0.0, 9.0], 4)[-1] > 1
    alt = [1.0, -1.0] * 20
    assert rolling_autocorr(alt, 10)[-1] == pytest.approx(-1.0)  # always reverses
    trend = [float(i) for i in range(40)]
    assert rolling_autocorr(trend, 10)[-1] == pytest.approx(1.0)


def test_lower_wick_reversal_by_hand():
    from autobot.research.strategies import lower_wick_reversal

    rng, c = random.Random(3), [100.0]
    for _ in range(300):
        c.append(c[-1] * math.exp(rng.gauss(0, 0.002)))
    high, low = [x * 1.001 for x in c], [x * 0.999 for x in c]
    c.append(c[-1] * 0.999)  # hour 301 closes nearly flat...
    high.append(c[-2] * 1.0)
    low.append(c[-2] * 0.95)  # ...after plunging 5% inside the hour: a long lower wick
    c += [c[-1]] * 5
    high += [x * 1.001 for x in c[-5:]]
    low += [x * 0.999 for x in c[-5:]]
    exp = lower_wick_reversal(c, {"k": 4, "hold": 3, "highs": high, "lows": low})
    assert exp[300] == 0.0 and exp[301:304] == [1.0, 1.0, 1.0] and exp[304] == 0.0
    # The same plunge that closes at the low is not a reversal:
    c2 = c[:301] + [c[300] * 0.95] + c[302:]
    assert lower_wick_reversal(c2, {"k": 4, "hold": 3, "highs": high, "lows": low})[301] == 0.0


def test_cme_gap_fill_buys_a_weekend_gap_and_sells_when_filled():
    from autobot.research.strategies import cme_gap_fill

    friday_20 = MONDAY_2024 + 4 * 86_400_000 + 20 * HOUR_MS  # Fri 5 Jan 2024 20:00 UTC
    times = [friday_20 + i * HOUR_MS for i in range(60)]
    c = [100.0] + [97.0] * 49 + [98.0, 99.0, 100.5] + [100.5] * 7
    exp = cme_gap_fill(c, {"gap": 0.02, "hold": 72, "bars_per_year": HOURLY, "times": times})
    sunday_21 = 49  # Fri 20:00 + 49 h = Sun 21:00, the bar that closes at the CME reopen
    assert exp[sunday_21 - 1] == 0.0 and exp[sunday_21] == 1.0  # 3% below Friday's close: buy
    assert exp[51] == 1.0 and exp[52] == 0.0  # back above Friday's 100: gap filled, sell
    assert cme_gap_fill(c, {"gap": 0.05, "hold": 72, "bars_per_year": HOURLY, "times": times}) == [0.0] * 60


def test_residual_reversion_finds_a_coin_specific_overreaction():
    rng = random.Random(61)
    market, a, b, gap = 0.0, [], [], 0.0
    for _ in range(9000):
        m = rng.gauss(0, 0.001)
        market += m
        gap = 0.85 * gap + rng.gauss(0, 0.004)  # coin A's own moves fade within hours
        a.append(3000 * math.exp(market + gap))
        b.append(3000 * math.exp(market))
    fams = [family("buy_and_hold"), family("residual_reversion")]
    r = by_name(evaluate(a, 0.0, HOURLY, families=fams, other=b))["residual_reversion"]
    assert r.verdict == "pass", r.reasons


def test_high_low_strategies_need_highs_and_lows():
    closes = random_walk(seed=71)
    names = {r.family for r in evaluate(closes, COST, HOURLY).results}
    assert "lower_wick_reversal" not in names and "close_strength" not in names
    high, low = high_low(closes)
    names = {r.family for r in evaluate(closes, COST, HOURLY, highs=high, lows=low).results}
    assert {"lower_wick_reversal", "close_strength"} <= names
    with pytest.raises(ValueError, match="highs and lows"):
        evaluate(closes, COST, HOURLY, highs=high, lows=None)

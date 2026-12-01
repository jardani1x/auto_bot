from __future__ import annotations

import re
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from autobot.bot import Bot, make_strategy, warm_up_from_okx
from autobot.broker import LiveBroker, PaperBroker
from autobot.config import ConfigError, load_settings
from autobot.dashboard.app import create_app
from autobot.db import Database
from autobot.research.strategies import calm_trend
from autobot.strategy import CalmTrendStrategy, LowerWickStrategy, SmaCrossStrategy, Target

from .conftest import ListFeed

D = Decimal
UP_THEN_DOWN = [3000, 3000, 3000, 3000, 3030, 3060, 3090, 3060, 3000, 2950, 2900, 2880, 2870]


def run(settings, prices):
    db = Database(settings.db_path)
    bot = Bot(settings, ListFeed(prices), db, PaperBroker(settings))
    for _ in prices:
        bot.step()
    return bot, db


def test_bot_trades_and_db_replays_to_same_state(settings):
    bot, db = run(settings, UP_THEN_DOWN)
    trades = db.query("SELECT side FROM trades ORDER BY id")
    assert any(t["side"] == "buy" for t in trades) and any(t["side"] == "sell" for t in trades)
    replayed = db.replay_portfolio(D(1000))
    assert replayed.cash == bot.pf.cash and replayed.qty == bot.pf.qty
    assert db.query("SELECT count(*) n FROM prices")[0]["n"] == len(UP_THEN_DOWN)


def test_restart_keeps_portfolio_and_warmup(settings):
    bot, db = run(settings, UP_THEN_DOWN[:6])
    cash, qty = bot.pf.cash, bot.pf.qty
    db.close()
    db2 = Database(settings.db_path)
    bot2 = Bot(settings, ListFeed([3100]), db2, PaperBroker(settings))
    assert bot2.pf.cash == cash and bot2.pf.qty == qty
    assert bot2.strategy.ready


def test_feed_error_is_logged_not_fatal(settings):
    bot, db = run(settings, [])
    result = bot.step()
    assert result.tick is None and bot.consecutive_errors == 1
    assert db.query("SELECT count(*) n FROM events WHERE level='error'")[0]["n"] == 1


def test_price_spike_ignored(settings):
    _, db = run(settings, [3000, 9000])
    assert db.query("SELECT count(*) n FROM prices")[0]["n"] == 1
    assert "ignored" in db.query("SELECT message FROM events ORDER BY id DESC LIMIT 1")[0]["message"]


def test_kill_switch_stops_bot(settings):
    db = Database(settings.db_path)
    db.set_kill_switch(True, "test")
    bot = Bot(settings, ListFeed(UP_THEN_DOWN), db, PaperBroker(settings))
    for _ in UP_THEN_DOWN:
        bot.step()
    assert db.query("SELECT count(*) n FROM trades")[0]["n"] == 0


def test_dashboard_endpoints_and_kill(settings):
    run(settings, UP_THEN_DOWN)
    client = TestClient(create_app(settings), base_url="http://127.0.0.1")
    assert client.get("/").status_code == 200
    s = client.get("/api/summary").json()
    assert s["mode"] == "paper" and s["trade_count"] > 0
    # Identity holds in what the dashboard shows.
    lhs = D(s["net_pnl"])
    rhs = D(s["realized_pnl"]) + D(s["unrealized_pnl"]) - D(s["fees_paid"])
    assert abs(lhs - rhs) < D("0.00001")
    assert len(client.get("/api/trades").json()) == s["trade_count"]
    assert client.get("/api/equity").json()
    assert client.post("/api/kill", json={"on": True, "reason": "t"}).json() == {"kill_switch": True}
    assert client.get("/api/summary").json()["kill_switch"] is True


def test_dashboard_refuses_cross_origin_and_foreign_host(settings):
    client = TestClient(create_app(settings), base_url="http://127.0.0.1")
    r = client.post("/api/kill", json={"on": False}, headers={"origin": "https://evil.example"})
    assert r.status_code == 403
    r = client.get("/api/summary", headers={"host": "evil.example"})
    assert r.status_code == 400
    r = client.post("/api/kill", content="on=false", headers={"content-type": "application/x-www-form-urlencoded"})
    assert r.status_code == 422


def test_live_mode_refused(tmp_path):
    with pytest.raises(ConfigError):
        load_settings({"TRADING_MODE": "live", "DB_PATH": str(tmp_path / "x")}, dotenv_path=None)
    with pytest.raises(NotImplementedError):
        LiveBroker()


def test_no_signing_code_in_package():
    """Guardrail: nothing in the package should be able to sign or send a transaction."""
    pkg = Path(__file__).resolve().parents[1] / "autobot"
    banned = re.compile(r"sign_transaction|send_raw_transaction|eth_sendRawTransaction\"\)|eth_account|private_key\s*=")
    for f in pkg.rglob("*.py"):
        text = f.read_text(encoding="utf-8")
        assert not banned.search(text), f"{f} contains signing code"


def test_real_price_move_is_accepted_after_confirmation(settings):
    # 3000 -> 3600 is a 20% jump. One outlier is ignored; three consistent ticks re-anchor.
    bot, db = run(settings, [3000, 3600, 3610, 3605])
    prices = [r["price"] for r in db.query("SELECT price FROM prices ORDER BY id")]
    assert prices == ["3000", "3605"]
    assert bot.last_price == D(3605)


def test_inconsistent_outliers_never_accepted(settings):
    _, db = run(settings, [3000, 9000, 100, 9000, 100, 3010])
    prices = [r["price"] for r in db.query("SELECT price FROM prices ORDER BY id")]
    assert prices == ["3000", "3010"]


def test_dashboard_cannot_be_exposed(tmp_path):
    with pytest.raises(ConfigError):
        load_settings({"DASHBOARD_HOST": "0.0.0.0", "DB_PATH": str(tmp_path / "x")}, dotenv_path=None)


def test_failed_trade_write_leaves_portfolio_unchanged(settings, monkeypatch):
    import sqlite3

    db = Database(settings.db_path)
    bot = Bot(settings, ListFeed(UP_THEN_DOWN), db, PaperBroker(settings))

    def boom(*_a, **_k):
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr(db, "record_trade_and_equity", boom)
    for _ in UP_THEN_DOWN:
        try:
            bot.step()
        except sqlite3.OperationalError:
            pass
    assert bot.pf.qty == 0 and bot.pf.cash == D(1000) and bot.pf.trade_count == 0
    monkeypatch.undo()
    assert db.replay_portfolio(D(1000)).qty == bot.pf.qty


# --- calm_trend in the live bot ------------------------------------------------------

T0 = datetime(2026, 1, 1, tzinfo=timezone.utc)


def test_calm_trend_turns_ticks_into_hourly_closes():
    """Several ticks per hour; only the last price of each finished hour counts."""
    s = CalmTrendStrategy(lookback_hours=3, er_min=0.5)
    hourly = [100.0, 101.0, 102.0, 103.0]
    for h, close in enumerate(hourly):
        for m, wobble in ((0, -5.0), (20, 7.0), (59, 0.0)):  # wobbles inside the hour must not matter
            got = s.update(D(str(close + wobble)), T0 + timedelta(hours=h, minutes=m))
    assert got is None  # hour 3 has not finished yet, so only 3 closes are known
    assert s.update(D("90"), T0 + timedelta(hours=4)) is Target.LONG  # hour 3 finished: clean rise
    assert list(s._closes) == hourly


def test_live_calm_trend_matches_the_lab():
    """The live strategy must decide exactly what the lab's calm_trend would on the same hourly closes."""
    import math
    import random

    rng, closes = random.Random(3), [3000.0]
    for _ in range(400):
        closes.append(closes[-1] * math.exp(rng.gauss(0, 0.01)))
    lab = calm_trend(closes, {"lookback": 24, "er_min": 0.2})
    live = CalmTrendStrategy(24, 0.2)
    decisions = []
    for h, c in enumerate(closes):
        live.update(D(str(c)), T0 + timedelta(hours=h, minutes=59))
        decisions.append(live.update(D(str(c)), T0 + timedelta(hours=h + 1)))  # first tick of the next hour
    for h in range(25, len(closes)):
        want = Target.LONG if lab[h] > 0 else Target.FLAT
        assert decisions[h] is want, h


def test_strategy_setting_picks_strategy_and_its_own_database(tmp_path):
    s = load_settings({"FEED": "okx", "STRATEGY": "calm_trend"}, dotenv_path=None)
    assert s.db_path.name == "autobot-okx-calm_trend.sqlite3"  # never mixed with the sma_cross history
    assert isinstance(make_strategy(s), CalmTrendStrategy)
    assert isinstance(make_strategy(load_settings({}, dotenv_path=None)), SmaCrossStrategy)
    for bad in ({"STRATEGY": "magic"}, {"CALM_ER_MIN": "1.5"}, {"CALM_LOOKBACK_HOURS": "1"}):
        with pytest.raises(ConfigError):
            load_settings(bad, dotenv_path=None)


def test_calm_trend_bot_trades_and_warm_up_failure_is_logged(tmp_path, monkeypatch):
    from autobot import bot as bot_module
    from autobot.research.data import Candle, DataError

    s = load_settings(
        {
            "STRATEGY": "calm_trend",
            "CALM_LOOKBACK_HOURS": "3",
            "CALM_ER_MIN": "0.5",
            "DB_PATH": str(tmp_path / "c.sqlite3"),
        },
        dotenv_path=None,
    )
    db = Database(s.db_path)
    strat = make_strategy(s)
    assert isinstance(strat, CalmTrendStrategy)

    def broken(*_a, **_k):
        raise DataError("offline")

    monkeypatch.setattr(bot_module, "fetch_okx_candles", broken)
    warm_up_from_okx(strat, s, db)
    assert "warm-up from OKX failed" in db.query("SELECT message FROM events ORDER BY id DESC LIMIT 1")[0]["message"]

    monkeypatch.setattr(
        bot_module, "fetch_okx_candles", lambda *a, **k: [Candle(i, 1, 1, 1, 3000.0 + i) for i in range(5)]
    )
    warm_up_from_okx(strat, s, db)
    assert strat.ready
    bot = Bot(s, ListFeed([3010, 3010]), db, PaperBroker(s), strategy=strat)
    assert bot.step().traded  # clean uptrend in the warm-up data: it buys straight away


# --- lower_wick in the live bot ------------------------------------------------------


def wicky_hours(n=900, seed=11):
    """Made-up hourly (high, low, close) with a long lower wick now and then. Returns (highs, lows, closes)."""
    import math
    import random

    rng, closes, highs, lows = random.Random(seed), [3000.0], [3001.0], [2999.0]
    for i in range(1, n):
        c = closes[-1] * math.exp(rng.gauss(0, 0.004))
        hi, lo = max(c, closes[-1]) * 1.001, min(c, closes[-1]) * 0.999
        if i % 37 == 0:
            lo = closes[-1] * 0.95  # a plunge inside the hour...
            c = max(c, lo + 0.8 * (hi - lo))  # ...that closes near the top of the hour's range
        closes.append(c)
        highs.append(max(hi, c))
        lows.append(min(lo, c))
    return highs, lows, closes


def test_live_lower_wick_matches_the_lab_hour_by_hour():
    from autobot.research.strategies import lower_wick_reversal

    highs, lows, closes = wicky_hours()
    lab = lower_wick_reversal(closes, {"k": 3, "hold": 24, "highs": highs, "lows": lows})
    assert sum(lab) > 50  # the planted wicks really trigger trades
    live = LowerWickStrategy(3, 24)  # no OKX: builds each hour from the prices it sees
    decisions = []
    for h, (hi, lo, c) in enumerate(zip(highs, lows, closes)):
        for minute, price in ((0, (hi + lo) / 2), (10, hi), (20, lo), (59, c)):  # four ticks inside the hour
            live.update(D(str(price)), T0 + timedelta(hours=h, minutes=minute))
        decisions.append(live.update(D(str(c)), T0 + timedelta(hours=h + 1)))  # first tick of the next hour
    start = LowerWickStrategy.USUAL_MOVE_HOURS + 2
    for h in range(start, len(closes)):
        want = Target.LONG if lab[h] > 0 else Target.FLAT
        assert decisions[h] is want, h


def test_lower_wick_prefers_okx_candles_and_fills_missed_hours():
    asked = []

    def okx(hour):
        asked.append(hour)
        return None if hour == T0 + timedelta(hours=2) else (110.0, 90.0, 100.0)

    s = LowerWickStrategy(3, 24, hour_source=okx)
    s.update(D("100"), T0)
    s.update(D("101"), T0 + timedelta(minutes=30))
    s.update(D("100"), T0 + timedelta(hours=1))  # hour 0 finished: OKX's candle is used
    assert s.last_bar_source == "okx" and list(s._lows) == [90.0]
    s.update(D("100"), T0 + timedelta(hours=1, minutes=30))
    s.update(D("100"), T0 + timedelta(hours=5))  # offline for hours 2-4: hour 1 + missed 2, 3, 4 asked
    assert asked == [T0 + timedelta(hours=h) for h in range(5)]
    assert len(s._closes) == 4  # hour 2 had no OKX candle and no prices of ours: skipped, not invented
    notes = s.pop_notes()
    assert any("missing hour skipped" in n for n in notes) and s.pop_notes() == []

    def broken(hour):
        raise OSError("offline")

    s2 = LowerWickStrategy(3, 24, hour_source=broken)
    s2.update(D("100"), T0)
    s2.update(D("99"), T0 + timedelta(minutes=30))
    s2.update(D("100"), T0 + timedelta(hours=1))
    assert s2.last_bar_source == "own ticks" and list(s2._lows) == [99.0]


def test_lower_wick_settings_and_its_own_database():
    s = load_settings({"FEED": "okx", "STRATEGY": "lower_wick"}, dotenv_path=None)
    assert s.db_path.name == "autobot-okx-lower_wick.sqlite3"
    strat = make_strategy(s)
    assert isinstance(strat, LowerWickStrategy) and strat.k == 3 and strat.hold == 24
    with pytest.raises(ConfigError, match="FEED=okx"):
        load_settings({"STRATEGY": "lower_wick"}, dotenv_path=None)
    with pytest.raises(ConfigError):
        load_settings({"FEED": "okx", "STRATEGY": "lower_wick", "WICK_K": "0"}, dotenv_path=None)


def test_lower_wick_bot_warms_up_trades_and_logs_the_hour(tmp_path, monkeypatch):
    from autobot import bot as bot_module
    from autobot.research.data import Candle

    s = load_settings(
        {"FEED": "okx", "STRATEGY": "lower_wick", "DB_PATH": str(tmp_path / "w.sqlite3")}, dotenv_path=None
    )
    db = Database(s.db_path)
    highs, lows, closes = wicky_hours(400)
    start_ms = int(T0.timestamp() * 1000)
    candles = [Candle(start_ms + i * 3_600_000, c, h, lo, c) for i, (h, lo, c) in enumerate(zip(highs, lows, closes))]
    monkeypatch.setattr(bot_module, "fetch_okx_candles", lambda *a, **k: candles)
    strat = make_strategy(s)
    assert isinstance(strat, LowerWickStrategy)
    warm_up_from_okx(strat, s, db)
    assert strat.ready and "lower_wick loaded 400 hourly" in db.query("SELECT message FROM events")[-1]["message"]
    # Force a known state: the last warm-up hour was a wick, so the bot should want to hold now.
    strat._highs[-1], strat._lows[-1], strat._closes[-2] = 3000.0, 2700.0, 3000.0
    strat._closes[-1] = 2990.0
    strat._decide()
    assert strat._want is Target.LONG
    bot = Bot(s, ListFeed([2990, 2990]), db, PaperBroker(s), strategy=strat)
    assert bot.step().traded

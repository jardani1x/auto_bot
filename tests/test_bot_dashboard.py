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


def wicky_hours(n=900, seed=11, every=(37,)):
    """Made-up hourly (high, low, close) with a long lower wick now and then. Returns (highs, lows, closes).

    A plunge-and-recover hour is planted whenever the hour number is a multiple of one of `every`.
    """
    import math
    import random

    rng, closes, highs, lows = random.Random(seed), [3000.0], [3001.0], [2999.0]
    for i in range(1, n):
        c = closes[-1] * math.exp(rng.gauss(0, 0.004))
        hi, lo = max(c, closes[-1]) * 1.001, min(c, closes[-1]) * 0.999
        if any(i % e == 0 for e in every):
            lo = closes[-1] * 0.95  # a plunge inside the hour...
            c = max(c, lo + 0.8 * (hi - lo))  # ...that closes near the top of the hour's range
        closes.append(c)
        highs.append(max(hi, c))
        lows.append(min(lo, c))
    return highs, lows, closes


@pytest.mark.parametrize(("hold", "every"), [(24, (37,)), (48, (37,)), (24, (5, 11, 37))])
def test_live_lower_wick_matches_the_lab_hour_by_hour(hold, every):
    """Fed tick by tick, the live strategy gives the lab's answer for every hour.

    hold=48 and the bursts of plunges make signals arrive while already holding (the lab ignores
    those), which a fresh recount on a short memory window would get wrong.
    """
    from autobot.research.strategies import lower_wick_reversal

    highs, lows, closes = wicky_hours(every=every)
    lab = lower_wick_reversal(closes, {"k": 3, "hold": hold, "highs": highs, "lows": lows})
    assert sum(lab) > 50  # the planted wicks really trigger trades
    live = LowerWickStrategy(3, hold)  # no OKX: builds each hour from the prices it sees
    decisions = []
    for h, (hi, lo, c) in enumerate(zip(highs, lows, closes)):
        for minute, price in ((0, (hi + lo) / 2), (10, hi), (20, lo), (59, c)):  # four ticks inside the hour
            live.update(D(str(price)), T0 + timedelta(hours=h, minutes=minute))
        decisions.append(live.update(D(str(c)), T0 + timedelta(hours=h + 1)))  # first tick of the next hour
    start = LowerWickStrategy.SIGNAL_HOURS
    assert all(d is None for d in decisions[: start - 1])
    for h in range(start - 1, len(closes)):
        want = Target.LONG if lab[h] > 0 else Target.FLAT
        assert decisions[h] is want, h


class FakeOkx:
    """Stands in for OKX: knows some hourly bars, records what was asked, can be switched off."""

    def __init__(self, bars):
        """`bars` maps an hour's start time to its (high, low, close)."""
        self.bars, self.asked, self.down = dict(bars), [], False

    def __call__(self, first, last):
        """Answer like okx_hour_source: every known bar from `first` to `last`."""
        self.asked.append((first, last))
        if self.down:
            raise OSError("offline")
        return {h: b for h, b in self.bars.items() if first <= h <= last}


def at(hours, minutes=0):
    """The time `hours` hours and `minutes` minutes after T0."""
    return T0 + timedelta(hours=hours, minutes=minutes)


def test_lower_wick_prefers_okx_candles_and_fills_missed_hours_in_one_call():
    """Each finished hour uses OKX's bar; a gap is filled with one download; unknown hours are skipped."""
    okx = FakeOkx({at(h): (110.0, 90.0, 100.0) for h in range(10) if h != 2})
    s = LowerWickStrategy(3, 24, hour_source=okx)
    s.update(D("100"), at(0))
    s.update(D("101"), at(0, 30))
    s.update(D("100"), at(1))  # hour 0 finished: OKX's candle is used
    assert s.last_bar_source == "okx" and list(s._lows) == [90.0]
    s.update(D("100"), at(1, 30))
    okx.asked.clear()
    s.update(D("100"), at(5))  # offline for hours 2-4
    assert okx.asked == [(at(1), at(4))]  # one download for the whole gap
    assert len(s._closes) == 4  # hour 2 had no OKX candle and no prices of ours: skipped, not invented
    notes = s.pop_notes()
    assert any("filled 2 earlier hours, skipped 1" in n for n in notes) and s.pop_notes() == []


def test_lower_wick_waits_a_few_minutes_for_okx_then_uses_its_own_prices():
    """If OKX answers but lacks the hour that just ended, it asks again; after 5 minutes it uses own ticks."""
    okx = FakeOkx({})
    s = LowerWickStrategy(3, 24, hour_source=okx)
    s.update(D("100"), at(0))
    s.update(D("99"), at(0, 30))
    s.update(D("100"), at(1))
    assert len(s._closes) == 0  # still waiting for OKX
    okx.bars[at(0)] = (105.0, 95.0, 100.0)  # OKX publishes it a minute later
    s.update(D("100"), at(1, 1))
    assert s.last_bar_source == "okx" and list(s._lows) == [95.0]
    s.update(D("100"), at(2))
    s.update(D("100"), at(2, 4))
    assert len(s._closes) == 1  # 4 minutes: still waiting
    s.update(D("100"), at(2, 5))
    assert s.last_bar_source == "own ticks" and len(s._closes) == 2

    okx.down = True  # OKX unreachable: no point waiting, use our own prices at once
    s.update(D("98"), at(2, 30))
    s.update(D("100"), at(3))
    assert s.last_bar_source == "own ticks" and len(s._closes) == 3 and list(s._lows)[-1] == 98.0


def test_lower_wick_fills_the_gap_after_warm_up_and_ignores_hours_it_already_has():
    """Warm-up ends at 08:00; the bot starts at 10:00, so the 09:00 hour must be fetched, not lost."""
    from autobot.research.data import Candle

    ms = int(T0.timestamp() * 1000)
    okx = FakeOkx({at(9): (120.0, 80.0, 100.0)})
    s = LowerWickStrategy(3, 24, hour_source=okx)
    s.warm_up_candles([Candle(ms + h * 3_600_000, 100.0, 101.0, 99.0, 100.0) for h in range(9)])
    assert s._last_bar_hour == at(8)
    s.update(D("100"), at(8, 59))  # our clock is a little behind: hour 8 is already stored
    assert len(s._closes) == 9
    s.update(D("100"), at(10))
    assert len(s._closes) == 10 and list(s._lows)[-1] == 80.0


def test_lower_wick_after_a_long_gap_fills_the_most_recent_hours():
    """Offline far longer than its memory: it still fills the latest hours instead of none."""
    okx = FakeOkx({at(h): (101.0, 99.0, 100.0) for h in range(1000)})
    s = LowerWickStrategy(3, 24, hour_source=okx)
    s.update(D("100"), at(0))
    s.update(D("100"), at(1))
    okx.asked.clear()
    s.update(D("100"), at(900))
    assert okx.asked == [(at(900 - s.history_hours), at(899))]
    assert s.ready and s._last_bar_hour == at(899)
    assert any("offline too long" in n for n in s.pop_notes())


def test_lower_wick_settings_and_its_own_database():
    """STRATEGY=lower_wick builds the strategy with its defaults, a database of its own, and needs OKX."""
    s = load_settings({"FEED": "okx", "STRATEGY": "lower_wick"}, dotenv_path=None)
    assert s.db_path.name == "autobot-okx-lower_wick.sqlite3"
    strat = make_strategy(s)
    assert isinstance(strat, LowerWickStrategy) and strat.k == 3 and strat.hold == 24
    with pytest.raises(ConfigError, match="FEED=okx"):
        load_settings({"STRATEGY": "lower_wick"}, dotenv_path=None)
    with pytest.raises(ConfigError):
        load_settings({"FEED": "okx", "STRATEGY": "lower_wick", "WICK_K": "0"}, dotenv_path=None)


def test_lower_wick_bot_warms_up_trades_and_logs_the_hour(tmp_path, monkeypatch):
    """The real bot wiring: warm up from (fake) OKX history, then a wick hour makes the bot buy."""
    from autobot import bot as bot_module
    from autobot.research.data import Candle

    s = load_settings(
        {"FEED": "okx", "STRATEGY": "lower_wick", "DB_PATH": str(tmp_path / "w.sqlite3")}, dotenv_path=None
    )
    db = Database(s.db_path)
    highs, lows, closes = wicky_hours(400, every=(10_000,))  # no planted wicks
    closes[-1], highs[-1], lows[-1] = closes[-2], closes[-2], closes[-2] * 0.9  # ...except the last hour
    start_ms = int(T0.timestamp() * 1000)
    candles = [Candle(start_ms + i * 3_600_000, c, h, lo, c) for i, (h, lo, c) in enumerate(zip(highs, lows, closes))]
    monkeypatch.setattr(bot_module, "fetch_okx_candles", lambda *a, **k: candles)
    strat = make_strategy(s)
    assert isinstance(strat, LowerWickStrategy)
    warm_up_from_okx(strat, s, db)
    assert strat.ready and "lower_wick loaded 400 hourly" in db.query("SELECT message FROM events")[-1]["message"]
    assert strat._want is Target.LONG  # the last warm-up hour was a wick: it wants to hold now
    bot = Bot(s, ListFeed([closes[-1], closes[-1]]), db, PaperBroker(s), strategy=strat)
    assert bot.step().traded

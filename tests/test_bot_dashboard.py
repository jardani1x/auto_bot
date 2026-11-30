from __future__ import annotations

import re
from decimal import Decimal
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from autobot.bot import Bot
from autobot.broker import LiveBroker, PaperBroker
from autobot.config import ConfigError, load_settings
from autobot.dashboard.app import create_app
from autobot.db import Database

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

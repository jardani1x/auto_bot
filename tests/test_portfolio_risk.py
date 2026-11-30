from __future__ import annotations

import random
from decimal import Decimal

import pytest

from autobot.portfolio import Fill, Portfolio, Side
from autobot.risk import RiskManager
from autobot.strategy import SmaCrossStrategy, Target

D = Decimal


def test_accounting_identity_random_trades():
    rng = random.Random(7)
    pf = Portfolio(starting_cash=D(1000))
    price = D(3000)
    for _ in range(500):
        price = price * D(str(1 + rng.gauss(0, 0.01)))
        if rng.random() < 0.5 and pf.cash > 20:
            qty = (D(str(rng.uniform(1, 15))) / price).quantize(D("1e-12"))
            pf.apply(Fill(Side.BUY, qty, price, price, D("0.03")))
        elif pf.qty > 0:
            qty = min(pf.qty, (D(str(rng.uniform(1, 30))) / price).quantize(D("1e-12")))
            pf.apply(Fill(Side.SELL, qty, price, price, D("0.03")))
        lhs = pf.equity(price) - pf.starting_cash
        rhs = pf.realized_pnl + pf.unrealized_pnl(price) - pf.fees_paid
        assert abs(lhs - rhs) < D("1e-18"), (lhs, rhs)
        assert pf.cash >= 0 and pf.qty >= 0


def test_round_trip_pnl_by_hand():
    pf = Portfolio(starting_cash=D(1000))
    pf.apply(Fill(Side.BUY, D("0.1"), D(2000), D(2000), D(1)))  # spend 200 + 1 fee
    assert pf.cash == D(799)
    realized = pf.apply(Fill(Side.SELL, D("0.1"), D(2100), D(2100), D(1)))  # get 210 - 1 fee
    assert realized == D(10)
    assert pf.cash == D(1008)
    assert pf.qty == 0 and pf.cost_basis == 0
    assert pf.net_pnl(D(2100)) == D(8)  # 10 realized - 2 fees


def test_cannot_oversell_or_overspend():
    pf = Portfolio(starting_cash=D(100))
    with pytest.raises(ValueError):
        pf.apply(Fill(Side.BUY, D(1), D(200), D(200), D(0)))
    with pytest.raises(ValueError):
        pf.apply(Fill(Side.SELL, D(1), D(200), D(200), D(0)))


def test_strategy_crossover():
    s = SmaCrossStrategy(2, 4)
    assert [s.update(D(p)) for p in (10, 10, 10)] == [None, None, None]
    assert s.update(D(12)) is Target.LONG
    for p in (8, 7):
        last = s.update(D(p))
    assert last is Target.FLAT


def test_risk_caps_buy_to_per_trade_limit(settings):
    r = RiskManager(settings)
    pf = Portfolio(starting_cash=D(1000))
    d = r.decide(Target.LONG, pf, D(3000), D(0), False)
    assert d.order is not None and d.order.side is Side.BUY
    assert d.order.qty * D(3000) * (1 + settings.slippage_rate) <= settings.max_trade_usd


def test_risk_respects_max_position(settings):
    r = RiskManager(settings)
    pf = Portfolio(starting_cash=D(1000))
    pf.apply(Fill(Side.BUY, D("0.0666"), D(3000), D(3000), D(0)))  # ~199.8 USD held, target 200
    d = r.decide(Target.LONG, pf, D(3000), D(0), False)
    assert d.order is None and "target" in d.note


def test_kill_switch_blocks_everything(settings):
    r = RiskManager(settings)
    pf = Portfolio(starting_cash=D(1000))
    pf.apply(Fill(Side.BUY, D("0.01"), D(3000), D(3000), D(0)))
    for t in (Target.LONG, Target.FLAT):
        assert r.decide(t, pf, D(3000), D(0), True).order is None


def test_daily_loss_trips_kill_switch(settings):
    r = RiskManager(settings)
    d = r.decide(Target.LONG, Portfolio(starting_cash=D(1000)), D(3000), D(-50), False)
    assert d.order is None and d.trip_kill_switch


def test_sell_is_chunked_and_finishes_without_dust(settings):
    r = RiskManager(settings)
    pf = Portfolio(starting_cash=D(1000))
    pf.apply(Fill(Side.BUY, D("0.06"), D(3000), D(3000), D(0)))  # 180 USD
    sells = 0
    while pf.qty > 0:
        d = r.decide(Target.FLAT, pf, D(3000), D(0), False)
        assert d.order is not None
        assert d.order.qty * D(3000) <= settings.max_trade_usd + settings.min_trade_usd
        pf.apply(Fill(Side.SELL, d.order.qty, D(3000), D(3000), D(0)))
        sells += 1
        assert sells < 10
    assert pf.qty == 0 and sells == 4


def test_buy_limited_by_cash(settings):
    r = RiskManager(settings)
    pf = Portfolio(starting_cash=D(20))
    d = r.decide(Target.LONG, pf, D(3000), D(0), False)
    assert d.order is not None
    fee = d.order.qty * D(3000) * (1 + settings.slippage_rate) * settings.trade_fee_rate + settings.fixed_fee_usd
    assert d.order.qty * D(3000) * (1 + settings.slippage_rate) + fee <= D(20)

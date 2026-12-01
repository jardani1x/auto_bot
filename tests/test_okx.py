from __future__ import annotations

import time
from decimal import Decimal

import pytest

from autobot.config import ConfigError, load_settings
from autobot.prices import OkxTickerFeed, PoolMismatchError, PriceFeedError

D = Decimal


def ticker(**over):
    row = {
        "instType": "SPOT",
        "instId": "ETH-USDT",
        "last": "3001.5",
        "bidPx": "3001.2",
        "askPx": "3001.4",
        "ts": str(int(time.time() * 1000)),
    }
    row.update(over)
    return {"code": "0", "msg": "", "data": [row]}


class FakeOkx(OkxTickerFeed):
    def __init__(self, payload, inst_id="ETH-USDT"):
        super().__init__("https://example.invalid", inst_id)
        self.payload = payload

    def _get_ticker(self):
        return self._parse(self.payload)


def test_mid_price_from_bid_ask():
    feed = FakeOkx(ticker())
    assert "ETH-USDT" in feed.verify()
    assert feed.latest().price == D("3001.3")
    assert feed.latest().source == "okx"


def test_falls_back_to_last_when_book_empty():
    assert FakeOkx(ticker(bidPx="", askPx="")).latest().price == D("3001.5")


@pytest.mark.parametrize(
    "payload, match",
    [
        ({"code": "51001", "msg": "Instrument ID does not exist", "data": []}, "51001"),
        ({"code": "0", "msg": "", "data": []}, "no ticker"),
        (ticker(bidPx="0", askPx="0", last="0"), "no usable price"),
        (ticker(ts=str(int((time.time() - 3600) * 1000))), "old"),
        (ticker(ts="garbage"), "timestamp"),
        ("not json object", "non-object"),
    ],
)
def test_bad_responses_raise_feed_error(payload, match):
    with pytest.raises(PriceFeedError, match=match):
        FakeOkx(payload).latest()


def test_wrong_instrument_refused():
    with pytest.raises(PoolMismatchError):
        FakeOkx(ticker(instId="BTC-USDT")).verify()
    with pytest.raises(PoolMismatchError):
        FakeOkx(ticker(instType="SWAP")).verify()


def test_okx_settings(tmp_path):
    s = load_settings({"FEED": "okx"}, dotenv_path=None)
    assert s.trade_fee_rate == D("0.001") and s.fixed_fee_usd == 0
    assert s.base_symbol == "ETH" and s.quote_symbol == "USDT"
    assert s.db_path.name == "autobot-okx.sqlite3"  # never mixes with the Base DEX history
    assert s.slippage_bps == D(2)
    dex = load_settings({}, dotenv_path=None)
    assert dex.db_path.name == "autobot.sqlite3" and dex.fixed_fee_usd == D("0.02")
    for bad in ({"FEED": "binance"}, {"FEED": "okx", "OKX_INST_ID": "eth/usdt;"}, {"OKX_BASE_URL": "http://x"}):
        with pytest.raises(ConfigError):
            load_settings(bad, dotenv_path=None)


def test_bot_trades_on_okx_prices(tmp_path):
    from autobot.bot import Bot
    from autobot.broker import PaperBroker
    from autobot.db import Database

    s = load_settings(
        {"FEED": "okx", "DB_PATH": str(tmp_path / "o.sqlite3"), "SMA_FAST": "2", "SMA_SLOW": "4"}, dotenv_path=None
    )
    prices = [3000, 3000, 3000, 3000, 3030, 3060, 3090]

    class Seq(FakeOkx):
        i = 0

        def _get_ticker(self):
            p = prices[min(Seq.i, len(prices) - 1)]
            Seq.i += 1
            return self._parse(ticker(bidPx=str(p - 0.1), askPx=str(p + 0.1)))

    db = Database(s.db_path)
    bot = Bot(s, Seq(None), db, PaperBroker(s))
    for _ in prices:
        bot.step()
    trades = db.query("SELECT fee_usd, notional, source FROM trades")
    assert trades and all(t["source"] == "okx" for t in trades)
    # OKX fee: 0.1% of notional, no gas.
    for t in trades:
        assert abs(D(t["fee_usd"]) - D(t["notional"]) * D("0.001")) < D("1e-12")

"""Tests for auto_bot. Run with:  python -m unittest discover -s tests

They use only Python's built-in `unittest`, fake prices and a fake OKX, so they
need no internet and no installs.
"""

from __future__ import annotations

import json
import os
import tempfile
import unittest
import urllib.error
import urllib.request
from pathlib import Path
from unittest import mock

from autobot import config
from autobot.bot import Bot
from autobot.broker import OkxBroker, PaperBroker
from autobot.config import LIVE_CONFIRM_PHRASE, load_settings, read_env_file, write_env_file
from autobot.config import Settings as RealSettings
from autobot.dashboard import start_dashboard
from autobot.okx import OkxClient, OkxError
from autobot.safety import Safety
from autobot.store import Store
from autobot.strategies import DcaStrategy, GridStrategy

def Settings(**values):  # noqa: N802 - stands in for the real class
    """Settings for tests. Many tests check DCA bookkeeping, so DCA unless told otherwise."""
    values.setdefault("strategy", "dca")
    return RealSettings(**values)


DAY = 86400.0
T0 = 1_780_000_000.0  # a fixed "now" so tests always behave the same


class FakePrices:
    """Pretends to be OKX's price feed. Set `.price` to move the market."""

    def __init__(self, price):
        """Start at `price`."""
        self.price = price
        self.now = T0
        self.candle_list = []

    def candles(self, symbol, bar="1H", limit=300):
        """Return whatever candles the test put in `candle_list`."""
        return self.candle_list

    def ticker(self, symbol):
        """Return the current fake price, stamped with the fake time."""
        if self.price is None:
            raise OkxError("internet down")
        return {"price": self.price, "ts": self.now}


class TempDirTest(unittest.TestCase):
    """Gives each test a fresh temporary folder and database."""

    def setUp(self):
        """Make the temp folder and an empty store."""
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)
        self.store = Store(self.dir / "t.sqlite3")
        self.store.log = lambda msg, level="info": None  # keep test output quiet

    def tearDown(self):
        """Clean up."""
        self.store.close()
        self.tmp.cleanup()

    def make_bot(self, settings, price):
        """A paper bot wired to fake prices and a temp STOP file location."""
        prices = FakePrices(price)
        safety = Safety(self.store, settings, stop_file=self.dir / "STOP")
        bot = Bot(settings, self.store, prices=prices, safety=safety)
        return bot, prices


# --------------------------------------------------------------------- config


class ConfigTests(TempDirTest):
    def test_defaults_are_valid_paper_ma_cross(self):
        s = RealSettings()
        self.assertEqual((s.mode, s.strategy), ("paper", "ma_cross"))
        self.assertEqual(s.problems(), [])

    def test_env_file_round_trip_keeps_comments(self):
        path = self.dir / ".env"
        path.write_text("# note: a=b\nMODE=paper\nDCA_USDT='5'\n", encoding="utf-8")
        write_env_file(path, {"MODE": "demo", "NEW_ONE": "1"})
        text = path.read_text(encoding="utf-8")
        self.assertIn("# note: a=b", text)
        self.assertEqual(read_env_file(path), {"MODE": "demo", "DCA_USDT": "5", "NEW_ONE": "1"})

    def test_load_settings_parses_types_and_case(self):
        path = self.dir / ".env"
        path.write_text("mode=x\nMODE=Paper\nSYMBOL=eth-usdt\nGRID_LEVELS=7\nDCA_USDT=2.5\n")
        s = load_settings(path)
        self.assertEqual((s.mode, s.symbol, s.grid_levels, s.dca_usdt), ("paper", "ETH-USDT", 7, 2.5))

    def test_bad_number_gives_clear_error(self):
        path = self.dir / ".env"
        path.write_text("DCA_USDT=ten\n")
        with self.assertRaisesRegex(ValueError, "DCA_USDT should be a number"):
            load_settings(path)

    def test_environment_variable_overrides_file(self):
        path = self.dir / ".env"
        path.write_text("MODE=paper\n")
        with mock.patch.dict(os.environ, {"MODE": "demo"}):
            self.assertEqual(load_settings(path).mode, "demo")

    def test_live_is_locked_without_exact_phrase(self):
        s = Settings(mode="live", okx_api_key="k", okx_api_secret="s", okx_api_passphrase="p")
        self.assertTrue(any("locked" in p for p in s.problems()))
        s.live_confirm = LIVE_CONFIRM_PHRASE
        self.assertEqual(s.problems(), [])

    def test_demo_needs_keys(self):
        self.assertTrue(any("API key" in p for p in Settings(mode="demo").problems()))

    def test_grid_too_tight_for_fees_is_refused(self):
        s = Settings(strategy="grid", grid_low=100, grid_high=101, grid_levels=10)
        self.assertTrue(any("fees eat the profit" in p for p in s.problems()))
        s = Settings(strategy="grid", grid_low=100, grid_high=130, grid_levels=10)
        self.assertEqual(s.problems(), [])

    def test_grid_lines_are_even_in_percent(self):
        s = Settings(strategy="grid", grid_low=100, grid_high=400, grid_levels=3)
        lines = s.grid_lines()
        self.assertAlmostEqual(lines[1], 200)
        self.assertAlmostEqual(lines[2], 400)
        self.assertAlmostEqual(s.grid_step_pct(), 100)

    def test_dca_schedule_must_fit_daily_limit(self):
        self.assertTrue(any("per day" in p for p in Settings(dca_usdt=10, dca_every_hours=1).problems()))
        self.assertEqual(Settings(dca_usdt=10, dca_every_hours=168).problems(), [])

    def test_order_bigger_than_limit_is_flagged(self):
        self.assertTrue(Settings(dca_usdt=60, max_order_usdt=50).problems())


# ------------------------------------------------------------------------ okx


class OkxClientTests(unittest.TestCase):
    def test_signature_matches_okx_recipe(self):
        # Independent check: OKX signs base64(HMAC-SHA256(secret, ts+method+path+body)).
        import base64, hashlib, hmac  # noqa: E401

        c = OkxClient("k", "secret", "p")
        expected = base64.b64encode(
            hmac.new(b"secret", b"2020-12-08T09:08:57.715ZGET/api/v5/account/balance?ccy=BTC",
                     hashlib.sha256).digest()
        ).decode()
        self.assertEqual(
            c._sign("2020-12-08T09:08:57.715Z", "GET", "/api/v5/account/balance?ccy=BTC", ""), expected
        )

    def test_private_call_sends_headers_and_demo_flag(self):
        seen = {}

        def http(method, url, headers, body, timeout):
            seen.update(method=method, url=url, headers=headers, body=body)
            return json.dumps({"code": "0", "data": [{"details": [{"ccy": "USDT", "availBal": "12.5"}]}]})

        c = OkxClient("key", "sec", "pass", demo=True, http=http)
        self.assertEqual(c.balances(["USDT", "BTC"]), {"USDT": 12.5, "BTC": 0.0})
        h = seen["headers"]
        self.assertEqual(h["OK-ACCESS-KEY"], "key")
        self.assertEqual(h["x-simulated-trading"], "1")
        self.assertRegex(h["OK-ACCESS-TIMESTAMP"], r"^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d\.\d{3}Z$")
        self.assertIn("ccy=USDT%2CBTC", seen["url"])

    def test_market_buy_body(self):
        seen = {}

        def http(method, url, headers, body, timeout):
            seen["body"] = json.loads(body)
            return json.dumps({"code": "0", "data": [{"ordId": "123", "sCode": "0"}]})

        c = OkxClient("k", "s", "p", http=http)
        self.assertEqual(c.market_order("BTC-USDT", "buy", 10, "abc"), "123")
        self.assertEqual(seen["body"]["tgtCcy"], "quote_ccy")
        self.assertEqual(seen["body"]["sz"], "10")
        self.assertEqual(seen["body"]["tdMode"], "cash")

    def test_candles_are_sorted_oldest_first_with_closed_flag(self):
        def http(*a):
            return json.dumps({"code": "0", "data": [
                ["1700003600000", "2", "3", "1", "2.5", "0", "0", "0", "0"],
                ["1700000000000", "1", "2", "0.5", "2", "0", "0", "0", "1"]]})

        candles = OkxClient(http=http).candles("BTC-USDT", "1H")
        self.assertEqual([c["time"] for c in candles], [1700000000, 1700003600])
        self.assertEqual([c["closed"] for c in candles], [True, False])
        self.assertEqual(candles[1]["close"], 2.5)

    def test_error_codes_get_plain_english_hint(self):
        def http(*a):
            return json.dumps({"code": "50105", "msg": "Passphrase incorrect", "data": []})

        with self.assertRaises(OkxError) as ctx:
            OkxClient("k", "s", "p", http=http).balances(["USDT"])
        self.assertIn("not your OKX login password", str(ctx.exception))
        self.assertEqual(ctx.exception.code, "50105")

    def test_order_rejection_uses_inner_reason(self):
        def http(*a):
            return json.dumps({"code": "1", "msg": "Operation failed",
                               "data": [{"sCode": "51008", "sMsg": "Insufficient balance"}]})

        with self.assertRaisesRegex(OkxError, "Insufficient balance"):
            OkxClient("k", "s", "p", http=http).market_order("BTC-USDT", "buy", 5, "x")

    def test_private_call_without_key_is_refused(self):
        with self.assertRaisesRegex(OkxError, "needs an OKX API key"):
            OkxClient().balances(["USDT"])


# --------------------------------------------------------------------- broker


class PaperBrokerTests(TempDirTest):
    def test_buy_then_sell_costs_fees_and_slippage(self):
        s = Settings(fee_pct=0.1, paper_slippage_pct=0.05, paper_start_usdt=100)
        b = PaperBroker(self.store, s)
        buy = b.buy(100, 1000)
        self.assertAlmostEqual(b.balances()["usdt"], 0)
        # 100 / 1000.5 coins, minus 0.1% fee
        self.assertAlmostEqual(buy["qty"], 100 / 1000.5 * 0.999)
        sell = b.sell(buy["qty"], 1000)
        # Round trip at an unchanged price loses roughly 2 * (0.1 + 0.05)% = 0.3%
        self.assertAlmostEqual(b.balances()["usdt"], 99.7, delta=0.01)
        self.assertGreater(sell["fee_usdt"], 0)

    def test_cannot_overspend(self):
        b = PaperBroker(self.store, Settings(paper_start_usdt=5))
        with self.assertRaises(OkxError):
            b.buy(10, 100)


class FakeOkx:
    """A fake OKX client for OkxBroker tests."""

    def __init__(self, fail_place=False):
        """`fail_place=True` simulates a timeout after OKX already took the order."""
        self.fail_place = fail_place
        self.placed = []

    def market_order(self, symbol, side, amount, client_id):
        """Record the order; maybe pretend the reply got lost."""
        self.placed.append((side, amount, client_id))
        if self.fail_place:
            raise OkxError("timed out")  # no code -> unclear whether it went through
        return "ord1"

    def order(self, symbol, order_id="", client_id=""):
        """Say the order filled. A buy's fee is in BTC, a sell's in USDT."""
        side = self.placed[-1][0]
        return {"order_id": "ord1", "state": "filled", "qty": 0.002, "price": 50000.0,
                "fee": 0.000002 if side == "buy" else 0.1,
                "fee_coin": "BTC" if side == "buy" else "USDT"}

    def instrument(self, symbol):
        """BTC-USDT style rules."""
        return {"min_qty": 0.00001, "qty_step": 0.00000001}

    def balances(self, coins):
        """Plenty of USDT."""
        return {c: 1000.0 for c in coins}


class OkxBrokerTests(TempDirTest):
    def test_buy_fill_takes_fee_from_coins(self):
        fake = FakeOkx()
        b = OkxBroker(self.store, Settings(mode="demo"), client=fake, sleep=lambda s: None)
        fill = b.buy(100, 50000)
        self.assertAlmostEqual(fill["qty"], 0.002 - 0.000002)
        self.assertAlmostEqual(fill["fee_usdt"], 0.1)
        self.assertAlmostEqual(fill["usdt"], 100)

    def test_lost_reply_is_looked_up_not_placed_twice(self):
        fake = FakeOkx(fail_place=True)
        b = OkxBroker(self.store, Settings(mode="demo"), client=fake, sleep=lambda s: None)
        fill = b.buy(100, 50000)
        self.assertEqual(len(fake.placed), 1)
        self.assertAlmostEqual(fill["price"], 50000)

    def test_unconfirmed_order_is_never_retried(self):
        class LostOkx(FakeOkx):
            def order(self, symbol, order_id="", client_id=""):
                raise OkxError("still no internet")

        fake = LostOkx(fail_place=True)
        s = Settings(mode="demo", okx_api_key="k", okx_api_secret="s", okx_api_passphrase="p")
        broker = OkxBroker(self.store, s, client=fake, sleep=lambda x: None)
        bot = Bot(s, self.store, prices=FakePrices(100.0), broker=broker,
                  safety=Safety(self.store, s, stop_file=self.dir / "STOP"))
        bot.tick(T0)
        bot.tick(T0 + 60)
        self.assertEqual(len(fake.placed), 1)  # sent once, never again
        self.assertEqual(self.store.recent_trades(), [])

    def test_refused_order_is_skipped_but_network_error_is_retried(self):
        class RefusingBroker(PaperBroker):
            error = OkxError("Order amount too small", code="51020")

            def buy(self, usdt, price, client_id=""):
                self.calls = getattr(self, "calls", 0) + 1
                raise self.error

        s = Settings()
        broker = RefusingBroker(self.store, s)
        prices = FakePrices(100.0)
        bot = Bot(s, self.store, prices=prices, broker=broker,
                  safety=Safety(self.store, s, stop_file=self.dir / "STOP"))
        bot.tick(T0)
        bot.tick(T0 + 60)
        self.assertEqual(broker.calls, 1)  # refused: not retried until the next scheduled buy
        broker.error = OkxError("timed out")
        prices.now = T0 + DAY
        bot.tick(T0 + DAY)
        bot.tick(T0 + DAY + 60)
        self.assertEqual(broker.calls, 3)  # network error: retried on the next check

    def test_unconfirmed_order_found_later_is_recorded_once(self):
        class SlowOkx(FakeOkx):
            reachable = False

            def order(self, symbol, order_id="", client_id=""):
                if not self.reachable:
                    raise OkxError("still no internet")
                return super().order(symbol, order_id, client_id)

        fake = SlowOkx(fail_place=True)
        s = Settings(mode="demo", okx_api_key="k", okx_api_secret="s", okx_api_passphrase="p")
        broker = OkxBroker(self.store, s, client=fake, sleep=lambda x: None)
        prices = FakePrices(100.0)
        bot = Bot(s, self.store, prices=prices, broker=broker,
                  safety=Safety(self.store, s, stop_file=self.dir / "STOP"))
        bot.tick(T0)
        self.assertIsNotNone(self.store.get("pending_order"))
        fake.reachable = True
        prices.now = T0 + 60
        bot.tick(T0 + 60)
        self.assertEqual(len(fake.placed), 1)
        self.assertEqual(len(self.store.recent_trades()), 1)
        self.assertIsNone(self.store.get("pending_order"))
        self.assertGreater(DcaStrategy(self.store, s).next_buy_at(), T0)  # schedule moved on

    def test_order_still_open_is_cancelled_and_final_amount_used(self):
        class PartialOkx(FakeOkx):
            cancelled = False

            def order(self, symbol, order_id="", client_id=""):
                info = super().order(symbol, order_id, client_id)
                if not self.cancelled:
                    return {**info, "state": "partially_filled", "qty": 0.001}
                return {**info, "state": "canceled", "qty": 0.0015}

            def cancel(self, symbol, order_id):
                self.cancelled = True

        fake = PartialOkx()
        b = OkxBroker(self.store, Settings(mode="demo"), client=fake, sleep=lambda s: None)
        fill = b.sell(0.002, 50000)
        self.assertTrue(fake.cancelled)
        self.assertAlmostEqual(fill["qty"], 0.0015)

    def test_balance_counts_only_coins_the_bot_bought(self):
        self.store.set("position_qty", 0.5)
        b = OkxBroker(self.store, Settings(mode="demo"), client=FakeOkx())
        self.assertEqual(b.balances(), {"usdt": 1000.0, "coin": 0.5})


# --------------------------------------------------------------------- safety


class SafetyTests(TempDirTest):
    def setUp(self):
        super().setUp()
        self.s = Settings(max_order_usdt=50, max_daily_spend_usdt=60, max_total_invested_usdt=100)
        self.safety = Safety(self.store, self.s, stop_file=self.dir / "STOP")

    def buy(self, usdt):
        return {"side": "buy", "usdt": usdt}

    def test_limits(self):
        self.assertEqual(self.safety.order_problem(self.buy(40), 1000, T0), "")
        self.assertIn("MAX_ORDER_USDT", self.safety.order_problem(self.buy(51), 1000, T0))
        self.assertIn("Not enough USDT", self.safety.order_problem(self.buy(40), 10, T0))
        self.store.add_trade({"ts": T0, "side": "buy", "symbol": "X", "qty": 1, "price": 1,
                              "usdt": 30, "fee_usdt": 0, "reason": ""})
        self.assertIn("MAX_DAILY", self.safety.order_problem(self.buy(40), 1000, T0))
        # Next UTC day the daily limit resets.
        self.assertEqual(self.safety.order_problem(self.buy(40), 1000, T0 + DAY), "")
        self.store.set("position_cost", 90)
        self.assertIn("MAX_TOTAL", self.safety.order_problem(self.buy(20), 1000, T0 + DAY))

    def test_stop_file_blocks_everything(self):
        (self.dir / "STOP").write_text("")
        self.assertIn("STOP", self.safety.order_problem(self.buy(1), 1000, T0))
        self.assertIn("STOP", self.safety.order_problem({"side": "sell", "qty": 1}, 0, T0))

    def test_stale_price(self):
        self.assertIn("old", self.safety.price_problem(100, T0 - 600, T0))
        self.assertEqual(self.safety.price_problem(100, T0 - 5, T0), "")

    def test_big_jump_needs_confirmation(self):
        self.assertEqual(self.safety.price_problem(100, T0, T0), "")
        self.assertIn("jumped", self.safety.price_problem(200, T0, T0))
        self.assertIn("jumped", self.safety.price_problem(200, T0, T0))
        self.assertEqual(self.safety.price_problem(200, T0, T0), "")  # third time: believed
        self.assertEqual(self.store.get("last_good_price"), 200)


# ----------------------------------------------------------------- strategies


class DcaTests(TempDirTest):
    def test_buys_now_then_waits_for_schedule(self):
        s = Settings(dca_usdt=10, dca_every_hours=24, paper_start_usdt=100)
        bot, prices = self.make_bot(s, 100.0)
        bot.tick(T0)
        bot.tick(T0 + 3600)
        self.assertEqual(len(self.store.recent_trades()), 1)
        prices.now = T0 + DAY
        bot.tick(T0 + DAY)
        self.assertEqual(len(self.store.recent_trades()), 2)

    def test_failed_buy_is_retried_blocked_buy_is_not(self):
        s = Settings(dca_usdt=10)
        dca = DcaStrategy(self.store, s)
        dca.after({"side": "buy"}, "failed", now=T0)
        self.assertEqual(dca.plan(100, T0)[0]["side"], "buy")
        dca.after({"side": "buy"}, "blocked", now=T0)
        self.assertEqual(dca.plan(100, T0 + 60), [])


class GridTests(TempDirTest):
    def settings(self, **extra):
        base = dict(strategy="grid", grid_low=90, grid_high=110, grid_levels=3,
                    grid_order_usdt=20, paper_slippage_pct=0, fee_pct=0.1)
        base.update(extra)
        return Settings(**base)  # lines: 90, ~99.50, 110

    def test_first_check_only_watches(self):
        bot, _ = self.make_bot(self.settings(), 95.0)
        bot.tick(T0)
        self.assertEqual(self.store.recent_trades(), [])

    def test_round_trip_buys_on_drop_and_sells_one_line_up(self):
        bot, prices = self.make_bot(self.settings(), 101.0)
        bot.tick(T0)                 # watch
        prices.price = 99.0
        bot.tick(T0 + 60)            # fell through ~99.50 -> buy
        trades = self.store.recent_trades()
        self.assertEqual([t["side"] for t in trades], ["buy"])
        prices.price = 105.0
        bot.tick(T0 + 120)           # below target 110 -> hold
        self.assertEqual(len(self.store.recent_trades()), 1)
        prices.price = 110.5
        bot.tick(T0 + 180)           # reached 110 -> sell
        sell = self.store.recent_trades()[0]
        self.assertEqual(sell["side"], "sell")
        # 20 USDT bought at 99, sold at 110.5 minus 0.1% fee both ways.
        expected = (20 / 99 * 0.999) * 110.5 * 0.999 - 20
        self.assertAlmostEqual(sell["realized_pnl"], expected, places=6)
        self.assertAlmostEqual(self.store.get("position_qty"), 0, places=12)
        self.assertAlmostEqual(self.store.get("position_cost"), 0, places=9)

    def test_gap_down_buys_each_line_once(self):
        bot, prices = self.make_bot(self.settings(), 111.0)
        bot.tick(T0)
        prices.price = 89.0
        # A 20% drop trips the jump guard: it must be seen 3 checks in a row before trading.
        bot.tick(T0 + 60)
        bot.tick(T0 + 61)
        self.assertEqual(self.store.recent_trades(), [])
        bot.tick(T0 + 62)
        self.assertEqual(len(self.store.recent_trades()), 2)  # lines 99.5 and 90 (top never buys)
        prices.price = 101
        bot.tick(T0 + 120)
        prices.price = 89.0
        bot.tick(T0 + 180)
        # line 90's slice sold at 99.5 then bought again; line 99.5's slice is still held
        sides = [t["side"] for t in reversed(self.store.recent_trades())]
        self.assertEqual(sides, ["buy", "buy", "sell", "buy"])

    def test_stop_below_sells_everything_and_pauses(self):
        bot, prices = self.make_bot(self.settings(grid_stop_below=80), 101.0)
        bot.tick(T0)
        prices.price = 95
        bot.tick(T0 + 60)
        prices.price = 82
        bot.tick(T0 + 120)
        prices.price = 79
        bot.tick(T0 + 130)
        self.assertEqual([t["side"] for t in self.store.recent_trades()[:2]], ["sell", "sell"])
        self.assertTrue(self.store.get("grid_stopped"))
        prices.price = 100
        bot.tick(T0 + 180)
        prices.price = 95
        bot.tick(T0 + 240)
        sides = [t["side"] for t in reversed(self.store.recent_trades())]
        self.assertEqual(sides, ["buy", "buy", "sell", "sell"])  # no new buys after the stop
        self.assertEqual(self.store.get("grid_lots"), {})

    def test_failed_stop_sell_is_retried_next_check(self):
        s = self.settings(grid_stop_below=80)
        grid = GridStrategy(self.store, s)
        self.store.set("grid_lots", {"90": {"buy_line": 90, "target": 99.5, "qty": 1, "cost": 90}})
        first = grid.plan(79, T0)
        grid.after(first[0], "failed")
        again = grid.plan(85, T0 + 60)  # price recovered a bit, but the stop still finishes selling
        self.assertEqual([a["side"] for a in again], ["sell"])

    def test_internet_failure_during_buy_is_retried(self):
        s = self.settings()
        grid = GridStrategy(self.store, s)
        self.store.set("grid_last_price", 101.0)
        action = grid.plan(99.0, T0)[0]
        grid.after(action, "failed")
        self.assertEqual(len(grid.plan(99.0, T0 + 60)), 1)

    def test_never_sells_more_than_the_bot_bought(self):
        bot, prices = self.make_bot(self.settings(), 101.0)
        self.store.set("grid_lots", {"99.5": {"buy_line": 99.5, "target": 110, "qty": 5, "cost": 1}})
        self.store.set("grid_last_price", 101.0)
        prices.price = 111
        bot.tick(T0)  # the bot holds 0 coins, so nothing is sold
        self.assertEqual(self.store.recent_trades(), [])


class MaCrossTests(TempDirTest):
    """The basic signal bot: buy when the fast average crosses above the slow one."""

    @staticmethod
    def candles(closes):
        """Hourly finished candles with these closing prices (the last one still open)."""
        out = [{"time": int(T0) - 100 * 3600 + i * 3600, "open": c, "high": c, "low": c,
                "close": c, "closed": True} for i, c in enumerate(closes)]
        out.append({**out[-1], "time": out[-1]["time"] + 3600, "closed": False, "close": 1e9})
        return out

    def settings(self):
        return Settings(strategy="ma_cross", ma_fast=2, ma_slow=4, ma_trade_usdt=20)

    def test_buys_on_cross_up_once_then_sells_on_cross_down(self):
        bot, prices = self.make_bot(self.settings(), 100.0)
        # Falling then a jump: MA2 crosses above MA4 on the last finished candle.
        prices.candle_list = self.candles([110, 108, 106, 104, 102, 100, 115])
        bot.tick(T0)
        bot.tick(T0 + 60)  # same candle again: no second buy
        self.assertEqual([t["side"] for t in self.store.recent_trades()], ["buy"])
        # A new candle that drops sharply: MA2 crosses below MA4 -> sell.
        prices.candle_list = self.candles([110, 108, 106, 104, 102, 100, 115, 70])
        prices.now = T0 + 3600
        bot.tick(T0 + 3600)
        sides = [t["side"] for t in reversed(self.store.recent_trades())]
        self.assertEqual(sides, ["buy", "sell"])
        self.assertFalse(self.store.get("ma_holding"))

    def test_open_candle_is_ignored(self):
        # The still-open candle has a huge close (1e9) in the helper; it must not trigger anything.
        bot, prices = self.make_bot(self.settings(), 100.0)
        prices.candle_list = self.candles([100, 100, 100, 100, 100, 100])
        bot.tick(T0)
        self.assertEqual(self.store.recent_trades(), [])

    def test_no_sell_signal_without_holding(self):
        bot, prices = self.make_bot(self.settings(), 100.0)
        prices.candle_list = self.candles([90, 92, 94, 96, 98, 100, 80])
        bot.tick(T0)
        self.assertEqual(self.store.recent_trades(), [])

    def test_failed_buy_is_retried_on_same_candle(self):
        from autobot.strategies import MaCrossStrategy

        s = self.settings()
        strat = MaCrossStrategy(self.store, s)
        candles = self.candles([110, 108, 106, 104, 102, 100, 115])
        action = strat.plan(100, T0, candles)[0]
        strat.after(action, "failed")
        self.assertEqual(len(strat.plan(100, T0 + 60, candles)), 1)

    def test_not_enough_history_does_nothing(self):
        from autobot.strategies import MaCrossStrategy

        strat = MaCrossStrategy(self.store, self.settings())
        self.assertEqual(strat.plan(100, T0, self.candles([1, 2])), [])
        self.assertEqual(strat.plan(100, T0, None), [])

    def test_moving_average_line_matches_simple_average(self):
        from autobot.strategies import sma, sma_line

        candles = self.candles([1, 2, 3, 4, 5])[:-1]
        line = sma_line(candles, 3)
        self.assertEqual([p["value"] for p in line], [2.0, 3.0, 4.0])
        self.assertEqual(sma([1, 2, 3, 4, 5], 3), 4.0)

    def test_bad_lengths_are_refused(self):
        self.assertTrue(Settings(strategy="ma_cross", ma_fast=50, ma_slow=20).problems())
        self.assertTrue(Settings(candle_bar="2H").problems())


# ------------------------------------------------------------------------ bot


class BotTests(TempDirTest):
    def test_crash_while_saving_leaves_nothing_half_saved(self):
        bot, prices = self.make_bot(Settings(paper_start_usdt=100), 100.0)

        def boom(*args, **kwargs):
            raise RuntimeError("power cut")

        bot.strategy.after = boom
        with self.assertRaises(RuntimeError):
            bot.tick(T0)
        # The paper wallet, position and trades are all unchanged.
        self.assertEqual(self.store.get("paper_usdt"), 100)
        self.assertEqual(self.store.get("position_qty", 0.0), 0.0)
        self.assertEqual(self.store.recent_trades(), [])
        self.assertIsNotNone(self.store.get("pending_order"))
        # Next check sorts out the note before doing anything else.
        bot.strategy = DcaStrategy(self.store, bot.settings)
        bot.tick(T0 + 60)
        self.assertIsNone(self.store.get("pending_order"))

    def test_price_feed_down_does_not_crash_or_trade(self):
        bot, prices = self.make_bot(Settings(), None)
        bot.tick(T0)
        self.assertEqual(self.store.recent_trades(), [])

    def test_stop_file_pauses_trading(self):
        bot, _ = self.make_bot(Settings(), 100.0)
        (self.dir / "STOP").write_text("")
        bot.tick(T0)
        self.assertEqual(self.store.recent_trades(), [])

    def test_snapshot_saved(self):
        bot, _ = self.make_bot(Settings(paper_start_usdt=100), 100.0)
        bot.tick(T0)
        snap = self.store.snapshots()[-1]
        self.assertAlmostEqual(snap["value"], 100 - 10 * (0.0015 / 1.0005), places=6)


# ------------------------------------------------------------------ dashboard


class DashboardTests(TempDirTest):
    def test_status_page_works_and_hides_keys(self):
        s = Settings(dashboard_port=0, okx_api_key="SECRETKEY", okx_api_secret="SECRET2")
        bot, _ = self.make_bot(s, 100.0)
        bot.tick(T0)
        self.store.db.commit()
        server = start_dashboard(s, self.dir / "t.sqlite3", self.dir / "STOP")
        try:
            port = server.server_address[1]
            body = urllib.request.urlopen(f"http://127.0.0.1:{port}/api/status", timeout=5).read()
            data = json.loads(body)
            self.assertEqual(data["buys"], 1)
            self.assertAlmostEqual(data["hold_value"], 1000)  # price unchanged since first check
            self.assertEqual(data["strategy"]["name"], "DCA (buy on a schedule)")
            self.assertNotIn(b"SECRET", body)
            page = urllib.request.urlopen(f"http://127.0.0.1:{port}/", timeout=5).read()
            self.assertIn(b"auto_bot", page)
            lib = urllib.request.urlopen(
                f"http://127.0.0.1:{port}/static/lightweight-charts-4.2.3.js", timeout=5).read()
            self.assertIn(b"createChart", lib)
            # Only the listed static files are served; nothing else in the folder.
            with self.assertRaises(urllib.error.HTTPError):
                urllib.request.urlopen(f"http://127.0.0.1:{port}/static/../dashboard.py", timeout=5)
            self.assertIn("candles", data)
        finally:
            server.shutdown()
            server.server_close()


# ----------------------------------------------------------------------- main


class MainTests(TempDirTest):
    def test_each_coin_pair_gets_its_own_database(self):
        from autobot.__main__ import db_path_for

        self.assertNotEqual(db_path_for(Settings(symbol="BTC-USDT")), db_path_for(Settings(symbol="ETH-USDT")))
        self.assertNotEqual(db_path_for(Settings(mode="paper")), db_path_for(Settings(mode="live")))

    def test_run_refuses_bad_settings(self):
        from autobot import __main__ as cli

        env = self.dir / ".env"
        env.write_text("MODE=live\n")
        with mock.patch.object(cli, "ENV_PATH", env), mock.patch("builtins.print"):
            self.assertEqual(cli.run_bot(open_browser=False), 2)

    def test_example_env_is_valid_and_has_every_setting(self):
        example = config.PROJECT_DIR / ".env.example"
        names = set(read_env_file(example))
        expected = {k.upper() for k in RealSettings.__dataclass_fields__}
        self.assertEqual(names, expected)
        self.assertEqual(load_settings(example).problems(), [])


if __name__ == "__main__":
    unittest.main()

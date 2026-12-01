"""The trading loop. Every POLL_SECONDS it does one round:

    get a price -> ask the strategy -> check risk limits -> paper trade -> save everything

To change WHAT it trades, see strategy.py. To change HOW MUCH, see the limits in your .env file.
"""

from __future__ import annotations

import copy
import logging
import math
import threading
import time
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from decimal import Decimal

from .broker import Broker
from .config import Settings
from .db import Database, iso
from .portfolio import Portfolio
from .prices import PriceFeed, PriceFeedError, PriceTick
from .research.data import DataError, fetch_okx_candles
from .risk import RiskManager
from .strategy import Bar, CalmTrendStrategy, HourSource, LowerWickStrategy, SmaCrossStrategy, Strategy

log = logging.getLogger("autobot")


def make_strategy(settings: Settings) -> Strategy:
    """Build the strategy named by STRATEGY in your .env file (sma_cross, calm_trend or lower_wick)."""
    if settings.strategy == "calm_trend":
        return CalmTrendStrategy(settings.calm_lookback_hours, float(settings.calm_er_min))
    if settings.strategy == "lower_wick":
        return LowerWickStrategy(float(settings.wick_k), settings.wick_hold_hours, okx_hour_source(settings))
    return SmaCrossStrategy(settings.sma_fast, settings.sma_slow)


def okx_hour_source(settings: Settings) -> HourSource:
    """Make a function that fetches the official hourly candles (high, low, close) from OKX.

    One call downloads every hour from `first` to `last` at once (so a long gap is one download,
    not one per hour). Hours OKX has not published yet are simply missing from the answer.
    """

    def fetch(first: datetime, last: datetime) -> dict[datetime, Bar]:
        """Ask OKX for the finished 1-hour candles that started from `first` to `last`."""
        first_ms, last_ms = int(first.timestamp() * 1000), int(last.timestamp() * 1000)
        days = max(1, math.ceil((time.time() * 1000 - first_ms) / 86_400_000) + 1)
        candles = fetch_okx_candles(
            settings.okx_base_url, settings.okx_inst_id, "1H", days, timeout=10, pause=0.1, endpoint="candles"
        )
        return {
            datetime.fromtimestamp(c.ts / 1000, tz=timezone.utc): (c.high, c.low, c.close)
            for c in candles
            if first_ms <= c.ts <= last_ms
        }

    return fetch


def warm_up_from_okx(strategy: CalmTrendStrategy | LowerWickStrategy, settings: Settings, db: Database) -> None:
    """Give an hourly strategy (calm_trend or lower_wick) recent hourly OKX candles, so it can decide at once.

    Without this it would need days of live prices first (a week for lower_wick).
    If OKX cannot be reached it says so in the Events table and warms up from live prices instead.
    """
    days = math.ceil(strategy.history_hours / 24) + 1
    try:
        candles = fetch_okx_candles(settings.okx_base_url, settings.okx_inst_id, "1H", days)
    except DataError as exc:
        db.log("warn", f"{strategy.name} warm-up from OKX failed ({exc}); warming up from live prices instead")
        return
    strategy.warm_up_candles(candles)
    state = "ready" if strategy.ready else "still warming up"
    db.log("info", f"{strategy.name} loaded {len(candles)} hourly {settings.okx_inst_id} candles from OKX ({state})")


@dataclass
class StepResult:
    """What happened in one loop step: the price we got (if any), a short note, and whether we traded."""

    tick: PriceTick | None
    note: str
    traded: bool = False


class Bot:
    """The trading loop. Each step: get a price, ask the strategy, check the risk limits, paper-trade, save."""

    def __init__(
        self,
        settings: Settings,
        feed: PriceFeed,
        db: Database,
        broker: Broker,
        strategy: Strategy | None = None,
        risk: RiskManager | None = None,
    ) -> None:
        """Set up the bot and pick up where it left off.

        Rebuilds your paper balance from the saved trades and reloads recent prices so a restart
        does not lose anything.
        """
        self.s = settings
        self.feed = feed
        self.db = db
        self.broker = broker
        self.strategy: Strategy = strategy or make_strategy(settings)
        self.risk = risk or RiskManager(settings)
        self.starting_cash = db.starting_cash(settings.starting_cash_usd)
        if self.starting_cash != settings.starting_cash_usd:
            db.log(
                "warn",
                f"STARTING_CASH_USD={settings.starting_cash_usd} ignored; this database started with "
                f"{self.starting_cash}. Use a new DB_PATH to start over.",
            )
        self.pf: Portfolio = db.replay_portfolio(self.starting_cash)
        # Warm the SMA strategy from stored prices of the same source, so a restart does not reset signals.
        # (calm_trend and lower_wick work on hourly prices instead; see warm_up_from_okx.)
        source = feed.source_name
        if isinstance(self.strategy, SmaCrossStrategy):
            warm = [Decimal(r["price"]) for r in db.recent_prices(settings.sma_slow) if r["source"] == source]
            self.strategy.warm_up(warm)
        last = db.last_price()
        self.last_price: Decimal | None = None
        self.last_price_ts: datetime | None = None
        if last is not None and last["source"] == source:
            self.last_price = Decimal(last["price"])
            self.last_price_ts = datetime.fromisoformat(last["ts"])
        self.consecutive_errors = 0
        self._rejected: list[Decimal] = []  # consecutive ticks refused by the jump guard

    def day_pnl(self, now: datetime, mark: Decimal) -> Decimal:
        """Profit or loss since midnight UTC (8 am Singapore time), in US dollars."""
        midnight = now.astimezone(timezone.utc).replace(hour=0, minute=0, second=0, microsecond=0)
        start_equity = self.db.equity_at_or_before(iso(midnight))
        if start_equity is None:
            start_equity = self.starting_cash
        return self.pf.equity(mark) - start_equity

    JUMP_CONFIRM_TICKS = 3
    JUMP_GUARD_WINDOW = timedelta(minutes=15)

    def _within_jump(self, a: Decimal, b: Decimal) -> bool:
        """True if price `a` is within MAX_PRICE_JUMP_PCT percent of price `b`."""
        return abs(a - b) / b * 100 <= self.s.max_price_jump_pct

    def _sane(self, price: Decimal, ts: datetime) -> bool:
        """Guard against a bad tick. A big move is accepted once it repeats for a few ticks,
        so a real crash or rally cannot lock the bot out forever."""
        if price <= 0:
            return False
        if self.last_price is None or self.last_price_ts is None or ts - self.last_price_ts > self.JUMP_GUARD_WINDOW:
            return True  # no recent reference price to compare against
        if self._within_jump(price, self.last_price):
            self._rejected.clear()
            return True
        if self._rejected and not self._within_jump(price, self._rejected[-1]):
            self._rejected.clear()  # the outliers disagree with each other: keep waiting
        self._rejected.append(price)
        if len(self._rejected) >= self.JUMP_CONFIRM_TICKS:
            self.db.log("warn", f"accepting new price level {price} after {len(self._rejected)} confirming ticks")
            self._rejected.clear()
            return True
        return False

    def step(self) -> StepResult:
        """Do one round: price -> strategy -> risk check -> paper trade -> save to the database.

        It never crashes on a bad price: errors are written to the Events table and the step is skipped.
        """
        try:
            tick = self.feed.latest()
        except PriceFeedError as exc:
            self.consecutive_errors += 1
            msg = f"price feed error ({self.consecutive_errors} in a row): {exc}"
            log.warning(msg)
            self.db.log("error", msg)
            return StepResult(None, msg)
        self.consecutive_errors = 0

        if not self._sane(tick.price, tick.ts):
            msg = f"ignored price {tick.price}: moved more than {self.s.max_price_jump_pct}% from {self.last_price}"
            log.warning(msg)
            self.db.log("warn", msg)
            return StepResult(tick, msg)

        self.last_price, self.last_price_ts = tick.price, tick.ts
        self.db.insert_price(tick.ts, tick.price, tick.source)
        target = self.strategy.update(tick.price, tick.ts)
        for note in getattr(self.strategy, "pop_notes", list)():
            self.db.log("info", note)  # e.g. lower_wick says which hourly bar it used
        kill = self.db.kill_switch_on()
        decision = self.risk.decide(target, self.pf, tick.price, self.day_pnl(tick.ts, tick.price), kill)

        if decision.trip_kill_switch:
            self.db.set_kill_switch(True, decision.note)

        if decision.order is None:
            self.db.insert_equity(tick.ts, self.pf, tick.price)
            return StepResult(tick, decision.note)

        fill = self.broker.execute(decision.order, tick.price)
        # Apply to a copy and only adopt it once the trade is safely in the database, so a failed
        # write cannot leave an in-memory position that the trades table (the source of truth) lacks.
        new_pf = copy.deepcopy(self.pf)
        realized = new_pf.apply(fill)  # raises before anything is written if the fill is impossible
        self.db.record_trade_and_equity(tick.ts, fill, realized, decision.order.reason, tick.source, new_pf, tick.price)
        self.pf = new_pf
        msg = f"PAPER {fill.side.value} {fill.qty:.6f} @ {fill.price:.2f} (fee {fill.fee_usd:.4f})"
        return StepResult(tick, msg, traded=True)

    def run(self, stop: threading.Event, max_steps: int | None = None) -> None:
        """Repeat `step()` every POLL_SECONDS until stopped.

        If prices keep failing, it waits longer between tries (up to 5 minutes) instead of hammering the server.
        """
        steps = 0
        while not stop.is_set():
            try:
                result = self.step()
                if result.tick is not None:
                    log.info("price %.4f | %s", result.tick.price, result.note)
            except Exception as exc:  # keep the loop alive, but record everything
                log.exception("unexpected error in step")
                self.db.log("error", f"unexpected error: {exc!r}")
            steps += 1
            if max_steps is not None and steps >= max_steps:
                break
            # Back off on repeated feed errors, capped at 5 minutes.
            backoff = min(2**self.consecutive_errors, 10) if self.consecutive_errors else 1
            deadline = time.monotonic() + min(self.s.poll_seconds * backoff, 300)
            # Wait in short slices: on Windows a long Event.wait() delays Ctrl+C until it times out.
            while not stop.is_set() and (remaining := deadline - time.monotonic()) > 0:
                stop.wait(min(remaining, 0.5))

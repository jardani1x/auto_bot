"""Command line: python -m autobot <command>

run         start the paper trading loop (add --simulate for an offline demo feed)
dashboard   start the web dashboard on http://127.0.0.1:8000
verify      check the RPC and pool are what the config says, print one price, then exit
kill        turn the kill switch on   (python -m autobot kill "reason")
unkill      turn the kill switch off
"""

from __future__ import annotations

import argparse
import logging
import signal
import sys
import threading
from pathlib import Path

from .broker import PaperBroker
from .config import ConfigError, Settings, load_settings
from .db import Database
from .prices import (
    JsonRpcClient,
    OkxTickerFeed,
    PoolMismatchError,
    PriceFeed,
    PriceFeedError,
    SimulatedFeed,
    UniswapV3PoolFeed,
)
from .research import cli as research_cli


def make_feed(s: Settings, simulate: bool) -> PriceFeed:
    """Pick where prices come from: fake demo prices, OKX, or the Uniswap pool on Base.

    The choice comes from FEED in your .env file (or --simulate for demo prices).
    """
    if simulate:
        return SimulatedFeed()
    if s.feed == "okx":
        return OkxTickerFeed(s.okx_base_url, s.okx_inst_id, timeout=s.rpc_timeout_seconds)
    return UniswapV3PoolFeed(
        JsonRpcClient(s.rpc_url, timeout=s.rpc_timeout_seconds),
        pool=s.pool_address,
        base_token=s.base_token,
        quote_token=s.quote_token,
        expected_fee=s.expected_pool_fee,
        expected_chain_id=s.chain_id,
    )


def cmd_run(s: Settings, simulate: bool, steps: int | None) -> int:
    """`autobot run`: check the price source, then start the trading loop until you press Ctrl+C.

    Returns 0 when it stopped normally, 2 if the market looks wrong, 3 if prices can't be reached.
    """
    from .bot import Bot, warm_up_from_okx
    from .strategy import CalmTrendStrategy, LowerWickStrategy

    feed = make_feed(s, simulate)
    try:
        print("verify:", feed.verify())
    except PoolMismatchError as exc:
        print(f"REFUSING TO START: {exc}", file=sys.stderr)
        return 2
    except PriceFeedError as exc:
        print(f"cannot reach the price source: {exc}", file=sys.stderr)
        return 3
    db = Database(s.db_path)
    print(f"database: {Path(s.db_path).resolve()}")
    bot = Bot(s, feed, db, PaperBroker(s))
    print(f"strategy: {bot.strategy.name}")
    if isinstance(bot.strategy, (CalmTrendStrategy, LowerWickStrategy)) and not simulate:
        print(f"loading recent hourly prices from OKX for {bot.strategy.name}...")
        warm_up_from_okx(bot.strategy, s, db)
    db.log("info", f"bot started (paper, feed={feed.source_name}, strategy={bot.strategy.name})")
    stop = threading.Event()

    def _stop(*_: object) -> None:
        """Called when you press Ctrl+C: asks the loop to finish its current step and stop."""
        print("\nstopping...")
        stop.set()

    signal.signal(signal.SIGINT, _stop)
    if hasattr(signal, "SIGTERM"):
        signal.signal(signal.SIGTERM, _stop)
    try:
        bot.run(stop, max_steps=steps)
    finally:
        db.log("info", "bot stopped")
        db.close()
    return 0


def cmd_dashboard(s: Settings) -> int:
    """`autobot dashboard`: start the web page at http://127.0.0.1:8000 (stop it with Ctrl+C)."""
    import uvicorn

    from .dashboard.app import create_app

    print(f"database: {Path(s.db_path).resolve()}")
    print(f"dashboard: http://{s.dashboard_host}:{s.dashboard_port}  (Ctrl+C to stop)")
    uvicorn.run(create_app(s), host=s.dashboard_host, port=s.dashboard_port, log_level="warning")
    return 0


def cmd_verify(s: Settings) -> int:
    """`autobot verify`: check the price source is the right market and print one live price."""
    feed = make_feed(s, simulate=False)
    try:
        print(feed.verify())
        tick = feed.latest()
    except (PoolMismatchError, PriceFeedError) as exc:
        print(f"FAILED: {exc}", file=sys.stderr)
        return 2
    print(f"price: {tick.price:.4f} {s.quote_symbol} per {s.base_symbol} at {tick.ts.isoformat()}")
    return 0


def main(argv: list[str] | None = None) -> int:
    """Read the command you typed (run, dashboard, verify, kill, unkill, research) and run it.

    Returns the exit code: 0 means success, anything else means something went wrong.
    """
    p = argparse.ArgumentParser(
        prog="autobot", description="Paper-trading bot (Base DEX or OKX prices) with a strategy lab."
    )
    sub = p.add_subparsers(dest="cmd", required=True)
    r = sub.add_parser("run")
    r.add_argument("--simulate", action="store_true", help="use an offline random-walk feed")
    r.add_argument("--steps", type=int, default=None, help="stop after N steps (for testing)")
    sub.add_parser("dashboard")
    sub.add_parser("verify")
    k = sub.add_parser("kill")
    k.add_argument("reason", nargs="?", default="manual stop from CLI")
    sub.add_parser("unkill")
    research_cli.add_parser(sub)
    args = p.parse_args(argv)

    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    try:
        s = load_settings()
    except ConfigError as exc:
        print(f"config error: {exc}", file=sys.stderr)
        return 1

    if args.cmd == "run":
        return cmd_run(s, args.simulate, args.steps)
    if args.cmd == "dashboard":
        return cmd_dashboard(s)
    if args.cmd == "verify":
        return cmd_verify(s)
    if args.cmd == "research":
        return research_cli.main(s, args)
    db = Database(s.db_path)
    try:
        db.set_kill_switch(args.cmd == "kill", args.reason if args.cmd == "kill" else "cleared from CLI")
        print("kill switch:", "ON" if db.kill_switch_on() else "off")
    finally:
        db.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())

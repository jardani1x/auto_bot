"""Command line entry point.

    python -m autobot            start the bot and dashboard (same as "run")
    python -m autobot setup      answer a few questions; writes your .env file
    python -m autobot check      check settings, price feed and (if set) your OKX key
"""

from __future__ import annotations

import getpass
import math
import shutil
import sys
import webbrowser
from pathlib import Path

from .config import LIVE_CONFIRM_PHRASE, PROJECT_DIR, Settings, load_settings, write_env_file
from .okx import OkxClient, OkxError

ENV_PATH = PROJECT_DIR / ".env"
EXAMPLE_PATH = PROJECT_DIR / ".env.example"
STOP_FILE = PROJECT_DIR / "STOP"


def db_path_for(settings: Settings) -> Path:
    """Each mode and coin pair gets its own database, so pretend and real trades
    (or BTC and ETH positions) never mix."""
    return PROJECT_DIR / "data" / f"autobot-{settings.mode}-{settings.symbol}.sqlite3"


def ensure_env_file() -> bool:
    """Create .env from .env.example if it is missing. Returns True if it was created."""
    if ENV_PATH.exists():
        return False
    shutil.copyfile(EXAMPLE_PATH, ENV_PATH)
    write_env_file(ENV_PATH, {})  # also locks file permissions on Linux/Mac/Pi
    return True


def ask(question: str, default: str = "", choices: tuple = ()) -> str:
    """Ask a question in the terminal. Pressing Enter accepts the [default]."""
    hint = f" [{default}]" if default else ""
    while True:
        answer = input(f"{question}{hint}: ").strip() or default
        if not choices or answer.lower() in choices:
            return answer.lower() if choices else answer
        print(f"  Please type one of: {', '.join(choices)}")


def ask_number(question: str, default: float | None) -> float:
    """Ask for a number, repeating until a valid positive number is typed.

    With no default (None or 0) the person must type a value.
    """
    while True:
        raw = ask(question, f"{default:g}" if default else "")
        try:
            value = float(raw.replace(",", ""))
            if value > 0:
                return value
        except ValueError:
            pass
        print("  Please type a number bigger than 0, e.g. 25")


KEY_GUIDE = """
How to make an OKX API key (about 3 minutes)
--------------------------------------------
1. Log in at okx.com (on a computer is easiest).
{demo_step}2. Click your profile picture (top right) -> "API" -> "Create API key".
3. Fill in:
     - Name:        auto_bot
     - Permissions: tick "Read" and "Trade" ONLY.
                    NEVER tick "Withdraw". Without it, nobody with the key can
                    take your coins out of OKX, even if the key leaks.
     - Passphrase:  make up a new password and write it down. This is NOT your
                    login password; OKX will ask for it below.
     - IP address:  optional. Leaving it empty is easier; adding your IP is safer.
4. OKX shows the "API key" and "Secret key". Copy each one into the questions
   below. (The secret is shown only once. If you lose it, delete the key and
   make a new one.)

What you type is hidden and saved only in the .env file on this computer.
It is never uploaded anywhere except to OKX itself.
"""

DEMO_STEP = (
    "   For PRACTICE money: at the top menu choose \"Trade\" -> \"Demo trading\" first,\n"
    "   then create the key from there. Demo keys only work with demo trading.\n"
)


def run_setup() -> int:
    """Walk through the settings one question at a time and write .env."""
    created = ensure_env_file()
    current = load_settings(ENV_PATH)
    print("\n=== auto_bot setup ===  (press Enter to keep the value in [brackets])\n")
    if created:
        print("Created a new .env file from .env.example.\n")

    print("Mode:\n  paper = pretend money, real prices, no key needed (start here)\n"
          "  demo  = OKX's practice account (needs a demo API key)\n"
          "  live  = REAL money (needs a real API key)\n")
    mode = ask("Mode", current.mode, ("paper", "demo", "live"))
    symbol = ask("Coin pair to trade (e.g. BTC-USDT, ETH-USDT)", current.symbol).upper()

    print("\nStrategy:\n"
          "  ma_cross = basic signal bot: buy when the fast average crosses above the slow one,\n"
          "             sell when it crosses back below (the chart shows both lines)\n"
          "  dca      = buy a fixed amount on a schedule, never sells (simplest)\n"
          "  grid     = buy a slice when price drops to a line, sell it one line higher\n")
    strategy = ask("Strategy", current.strategy, ("ma_cross", "dca", "grid"))
    updates = {"MODE": mode, "SYMBOL": symbol, "STRATEGY": strategy}

    if strategy == "ma_cross":
        bar = ask("Candle size (5m, 15m, 30m, 1H, 4H, 1D)", current.candle_bar)
        bar = bar.upper() if bar[-1:] in ("h", "d") else bar
        while True:
            fast = int(ask_number("Fast average length (candles)", current.ma_fast))
            slow = int(ask_number("Slow average length (candles, at most 250)", current.ma_slow))
            if 2 <= fast < slow <= 250:
                break
            print("  The fast length must be at least 2 and smaller than the slow one (max 250).")
        amount = ask_number("USDT to spend on each buy signal", current.ma_trade_usdt)
        updates.update({"CANDLE_BAR": bar, "MA_FAST": str(fast), "MA_SLOW": str(slow),
                        "MA_TRADE_USDT": f"{amount:g}"})
        order_size = amount
    elif strategy == "dca":
        amount = ask_number("USDT to spend each time", current.dca_usdt)
        hours = ask_number("Hours between buys (24 = daily, 168 = weekly)", current.dca_every_hours)
        updates.update({"DCA_USDT": f"{amount:g}", "DCA_EVERY_HOURS": f"{hours:g}"})
        order_size = amount
    else:
        price = 0.0
        try:
            price = OkxClient().ticker(symbol)["price"]
            print(f"\n{symbol} is about {price:,.2f} right now.")
        except OkxError as exc:
            print(f"\n(Could not fetch the price: {exc})")
            print("Type the range yourself (look up the price on okx.com).")
        low_default = current.grid_low or round(price * 0.85, 2)
        high_default = current.grid_high or round(price * 1.15, 2)
        print("Pick a range you expect the price to stay inside. Below the range the bot stops buying.")
        low = ask_number("GRID_LOW (bottom line)", low_default)
        while True:
            high = ask_number("GRID_HIGH (top line)", high_default if high_default > low else None)
            if high > low:
                break
            print("  GRID_HIGH must be above GRID_LOW.")
        # Most lines that still leave each gap at least twice the cost of a buy+sell.
        needed = 1 + 2 * current.round_trip_cost_pct / 100
        most_lines = max(2, int(1 + math.log(high / low) / math.log(needed)))
        if most_lines < 3:
            print("  That range is too narrow to beat fees. Widen it (run setup again).")
        while True:
            levels = int(ask_number(
                f"Number of lines, 3 to {min(most_lines, 100)} (fewer = bigger gaps = more profit per trip)",
                min(current.grid_levels, most_lines)))
            if 3 <= levels <= max(3, min(most_lines, 100)):
                break
            print(f"  Please pick between 3 and {min(most_lines, 100)}; more lines than that and fees eat the profit.")
        slice_usdt = ask_number("USDT per slice", current.grid_order_usdt)
        updates.update({"GRID_LOW": f"{low:g}", "GRID_HIGH": f"{high:g}",
                        "GRID_LEVELS": str(levels), "GRID_ORDER_USDT": f"{slice_usdt:g}"})
        order_size = slice_usdt
        print(f"Worst case: if price falls below {low:g}, up to {(levels - 1) * slice_usdt:g} USDT "
              "is held in coins at a loss.")

    print("\nSafety limits (the bot refuses any order that breaks these):")
    max_order = ask_number("Biggest single order in USDT", max(current.max_order_usdt, order_size))
    max_daily = ask_number("Most USDT to spend per day", max(current.max_daily_spend_usdt, max_order))
    max_total = ask_number("Most USDT tied up in coins at once", current.max_total_invested_usdt)
    updates.update({"MAX_ORDER_USDT": f"{max_order:g}", "MAX_DAILY_SPEND_USDT": f"{max_daily:g}",
                    "MAX_TOTAL_INVESTED_USDT": f"{max_total:g}"})

    if mode in ("demo", "live"):
        print(KEY_GUIDE.format(demo_step=DEMO_STEP if mode == "demo" else ""))
        if current.okx_api_key and ask("A key is already saved. Keep it? (y/n)", "y", ("y", "n")) == "y":
            key, secret, phrase = current.okx_api_key, current.okx_api_secret, current.okx_api_passphrase
        else:
            key = getpass.getpass("API key (hidden): ").strip()
            secret = getpass.getpass("Secret key (hidden): ").strip()
            phrase = getpass.getpass("Passphrase (hidden): ").strip()
        updates.update({"OKX_API_KEY": key, "OKX_API_SECRET": secret, "OKX_API_PASSPHRASE": phrase})
        print("\nTesting the key with OKX...")
        try:
            quote = Settings(symbol=symbol).quote_coin
            free = OkxClient(key, secret, phrase, demo=(mode == "demo")).balances([quote])
            print(f"  Key works. Free {quote}: {free[quote]:,.2f}")
        except OkxError as exc:
            print(f"  The key did not work yet: {exc}\n  Settings are saved anyway; fix the key and run setup again.")

    if mode == "live":
        print("\n!!! REAL MONEY !!!\nThe bot will spend real USDT within your limits above. "
              "Crypto can fall fast; only use money you can afford to lose.")
        typed = input(f'To unlock, type exactly:  {LIVE_CONFIRM_PHRASE}\n> ').strip()
        if typed == LIVE_CONFIRM_PHRASE:
            updates["LIVE_CONFIRM"] = LIVE_CONFIRM_PHRASE
        else:
            print("That did not match, so live mode stays locked. Switching back to paper.")
            updates.update({"MODE": "paper", "LIVE_CONFIRM": ""})
    else:
        updates["LIVE_CONFIRM"] = ""

    write_env_file(ENV_PATH, updates)
    problems = load_settings(ENV_PATH).problems()
    print("\nSaved to .env.")
    for p in problems:
        print(f"  ! {p}")
    print("All good. Start the bot with start.bat (Windows) or ./start.sh (Mac/Linux/Pi)."
          if not problems else "Fix the points above (run setup again), then start the bot.")
    return 0 if not problems else 1


def run_check() -> int:
    """Check settings, the price feed and (if one is set) the OKX key, without trading."""
    settings = load_settings(ENV_PATH)
    print(f"Mode {settings.mode}, {settings.symbol}, strategy {settings.strategy}")
    problems = settings.problems()
    for p in problems:
        print(f"  ! {p}")
    try:
        quote = OkxClient().ticker(settings.symbol)
        print(f"  OK  OKX price feed: {settings.symbol} = {quote['price']:,.2f}")
    except OkxError as exc:
        print(f"  !  Price feed failed: {exc}")
        problems.append("price")
    if settings.okx_api_key:
        try:
            client = OkxClient(settings.okx_api_key, settings.okx_api_secret,
                               settings.okx_api_passphrase, demo=(settings.mode == "demo"))
            free = client.balances([settings.quote_coin])
            print(f"  OK  OKX key works ({settings.mode}). Free {settings.quote_coin}: "
                  f"{free[settings.quote_coin]:,.2f}")
        except OkxError as exc:
            print(f"  !  OKX key problem: {exc}")
            problems.append("key")
    print("Everything looks fine." if not problems else "Please fix the points marked with !")
    return 0 if not problems else 1


def run_bot(open_browser: bool = True) -> int:
    """Start the dashboard and the trading loop. Stops cleanly on Ctrl+C."""
    from .bot import Bot
    from .dashboard import start_dashboard
    from .store import Store

    if ensure_env_file():
        print("No .env found, so one was created with safe defaults: PAPER mode (pretend money),\n"
              "DCA strategy. Run setup any time to change it.\n")
    try:
        settings = load_settings(ENV_PATH)
    except ValueError as exc:
        print(f"Problem in your .env file: {exc}")
        return 2
    problems = settings.problems()
    if problems:
        print("The bot cannot start yet:")
        for p in problems:
            print(f"  ! {p}")
        return 2

    if settings.mode == "live":
        print("*** LIVE MODE: REAL MONEY. Create a file named STOP in this folder to pause trading. ***")
    db_path = db_path_for(settings)
    store = Store(db_path)
    server = None
    try:
        server = start_dashboard(settings, db_path, STOP_FILE)
        host = "localhost" if settings.dashboard_host in ("127.0.0.1", "0.0.0.0") else settings.dashboard_host
        url = f"http://{host}:{settings.dashboard_port}"
        print(f"Dashboard: {url}")
        if settings.dashboard_host == "0.0.0.0":
            print("  (Also reachable from other devices on your network. It is read-only.)")
        if open_browser:
            try:
                webbrowser.open(url)
            except Exception:  # noqa: BLE001 - a missing browser is not a problem
                pass
    except OSError as exc:
        print(f"Dashboard could not start ({exc}). Is the bot already running? "
              "Change DASHBOARD_PORT in .env if another program uses that port.")
        store.close()
        return 2

    try:
        Bot(settings, store).run_forever()
    except KeyboardInterrupt:
        print("\nStopped. Your trades and balances are saved in", db_path)
    finally:
        if server:
            server.shutdown()
        store.close()
    return 0


def main(argv: list | None = None) -> int:
    """Read the command and run it."""
    args = list(sys.argv[1:] if argv is None else argv)
    command = args[0].lower() if args else "run"
    if command == "setup":
        try:
            return run_setup()
        except (KeyboardInterrupt, EOFError):
            print("\nSetup cancelled. Nothing more was changed.")
            return 1
    if command == "check":
        return run_check()
    if command == "run":
        return run_bot(open_browser="--no-browser" not in args)
    print(__doc__)
    return 0 if command in ("help", "-h", "--help") else 2


if __name__ == "__main__":
    sys.exit(main())

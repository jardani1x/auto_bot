"""Reads your settings from the `.env` file and checks they make sense.

The `.env` file is a plain text file with one `NAME=value` per line.
Lines starting with `#` are comments. Run `start` once and pick "setup"
to have it written for you.
"""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path

# The folder that holds this project (one level above the `autobot` package).
PROJECT_DIR = Path(__file__).resolve().parent.parent

# The exact sentence you must copy into LIVE_CONFIRM before real money is used.
LIVE_CONFIRM_PHRASE = "I understand I can lose real money"

VALID_MODES = ("paper", "demo", "live")
VALID_STRATEGIES = ("ma_cross", "dca", "grid")

# Candle sizes OKX offers that the bot understands, and how many seconds each one is.
BAR_SECONDS = {"5m": 300, "15m": 900, "30m": 1800, "1H": 3600, "4H": 14400, "1D": 86400}


def read_env_file(path: Path) -> dict:
    """Read a `.env` file into a dictionary. Missing file -> empty dictionary."""
    values = {}
    if not path.exists():
        return values
    for raw_line in path.read_text(encoding="utf-8-sig").splitlines():
        line = raw_line.strip()
        # Skip blank lines and comments.
        if not line or line.startswith("#") or "=" not in line:
            continue
        name, value = line.split("=", 1)
        value = value.strip()
        # Remove matching quotes, e.g. KEY="abc" -> abc
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
            value = value[1:-1]
        values[name.strip()] = value
    return values


def write_env_file(path: Path, updates: dict) -> None:
    """Change some NAME=value lines in a `.env` file, keeping comments and order.

    Names that are not in the file yet are added at the end.
    """
    lines = path.read_text(encoding="utf-8-sig").splitlines() if path.exists() else []
    remaining = dict(updates)
    new_lines = []
    for raw_line in lines:
        stripped = raw_line.strip()
        is_setting = "=" in stripped and not stripped.startswith("#")
        name = stripped.split("=", 1)[0].strip() if is_setting else None
        if name in remaining:
            new_lines.append(f"{name}={remaining.pop(name)}")
        else:
            new_lines.append(raw_line)
    for name, value in remaining.items():
        new_lines.append(f"{name}={value}")
    path.write_text("\n".join(new_lines) + "\n", encoding="utf-8")
    # On Linux/macOS/Raspberry Pi, make the file readable only by you (it may hold keys).
    try:
        os.chmod(path, 0o600)
    except OSError:
        pass  # Windows ignores this; that is fine.


@dataclass
class Settings:
    """Every setting the bot uses, with safe defaults."""

    mode: str = "paper"
    symbol: str = "BTC-USDT"
    strategy: str = "ma_cross"
    check_every_seconds: int = 60

    # Candle size for the chart and for signal strategies (5m, 15m, 30m, 1H, 4H, 1D).
    candle_bar: str = "1H"

    # MA cross = buy when the fast average crosses above the slow one, sell when it crosses below.
    ma_fast: int = 20
    ma_slow: int = 50
    ma_trade_usdt: float = 50.0

    # DCA = buy a fixed amount on a fixed schedule.
    dca_usdt: float = 10.0
    dca_every_hours: float = 24.0

    # Grid = buy a slice each time price drops to a line, sell it one line higher.
    grid_low: float = 0.0
    grid_high: float = 0.0
    grid_levels: int = 10
    grid_order_usdt: float = 20.0
    grid_stop_below: float = 0.0  # 0 = off. Sell everything if price falls under this.

    # Safety limits. These apply in every mode, including real money.
    max_order_usdt: float = 50.0
    max_daily_spend_usdt: float = 100.0
    max_total_invested_usdt: float = 500.0

    # Costs. OKX's standard spot fee is about 0.10% per trade (check your own tier).
    fee_pct: float = 0.10
    paper_slippage_pct: float = 0.05
    paper_start_usdt: float = 1000.0

    dashboard_host: str = "127.0.0.1"
    dashboard_port: int = 8080

    okx_api_key: str = field(default="", repr=False)
    okx_api_secret: str = field(default="", repr=False)
    okx_api_passphrase: str = field(default="", repr=False)
    live_confirm: str = ""

    @property
    def base_coin(self) -> str:
        """The coin being bought, e.g. 'BTC' for 'BTC-USDT'."""
        return self.symbol.split("-")[0]

    @property
    def quote_coin(self) -> str:
        """The coin you pay with, e.g. 'USDT' for 'BTC-USDT'."""
        return self.symbol.split("-")[1]

    @property
    def round_trip_cost_pct(self) -> float:
        """Rough cost in % of buying and later selling once (fees + slippage, both ways)."""
        return 2 * (self.fee_pct + self.paper_slippage_pct)

    def grid_lines(self) -> list:
        """The grid's price lines, evenly spaced in % terms from grid_low to grid_high."""
        if self.grid_levels < 2 or self.grid_low <= 0 or self.grid_high <= self.grid_low:
            return []
        ratio = (self.grid_high / self.grid_low) ** (1 / (self.grid_levels - 1))
        return [self.grid_low * ratio**i for i in range(self.grid_levels)]

    def grid_step_pct(self) -> float:
        """Gap between two neighbouring grid lines, in %."""
        lines = self.grid_lines()
        return (lines[1] / lines[0] - 1) * 100 if len(lines) >= 2 else 0.0

    def problems(self) -> list:
        """Return a list of plain-English problems. An empty list means all good."""
        found = []
        if self.mode not in VALID_MODES:
            found.append(f"MODE must be one of {', '.join(VALID_MODES)} (you have '{self.mode}').")
        if self.strategy not in VALID_STRATEGIES:
            found.append(
                f"STRATEGY must be one of {', '.join(VALID_STRATEGIES)} (you have '{self.strategy}')."
            )
        if self.symbol.count("-") != 1 or not self.symbol.isupper():
            found.append(f"SYMBOL should look like BTC-USDT (you have '{self.symbol}').")
        if self.check_every_seconds < 10:
            found.append("CHECK_EVERY_SECONDS must be at least 10 (OKX limits how often you can ask).")
        for name in ("max_order_usdt", "max_daily_spend_usdt", "max_total_invested_usdt"):
            if getattr(self, name) <= 0:
                found.append(f"{name.upper()} must be more than 0.")
        if self.fee_pct < 0 or self.paper_slippage_pct < 0:
            found.append("FEE_PCT and PAPER_SLIPPAGE_PCT cannot be negative.")

        if self.strategy == "dca":
            if self.dca_usdt <= 0 or self.dca_every_hours <= 0:
                found.append("DCA_USDT and DCA_EVERY_HOURS must both be more than 0.")
            elif self.dca_usdt > self.max_order_usdt:
                found.append(
                    f"DCA_USDT ({self.dca_usdt:g}) is bigger than MAX_ORDER_USDT "
                    f"({self.max_order_usdt:g}), so every buy would be blocked."
                )
            elif self.dca_usdt * max(1.0, 24 / self.dca_every_hours) > self.max_daily_spend_usdt:
                found.append(
                    f"DCA buys {self.dca_usdt:g} every {self.dca_every_hours:g} h, which is more "
                    f"than MAX_DAILY_SPEND_USDT ({self.max_daily_spend_usdt:g}) per day. "
                    "Raise the limit or buy less often."
                )

        if self.candle_bar not in BAR_SECONDS:
            found.append(f"CANDLE_BAR must be one of {', '.join(BAR_SECONDS)} (you have '{self.candle_bar}').")

        if self.strategy == "ma_cross":
            if self.ma_fast < 2 or self.ma_slow > 250 or self.ma_fast >= self.ma_slow:
                found.append(
                    "MA_FAST must be at least 2 and smaller than MA_SLOW, and MA_SLOW at most 250 "
                    f"(you have {self.ma_fast} and {self.ma_slow})."
                )
            if self.ma_trade_usdt <= 0:
                found.append("MA_TRADE_USDT must be more than 0.")
            elif self.ma_trade_usdt > self.max_order_usdt:
                found.append(
                    f"MA_TRADE_USDT ({self.ma_trade_usdt:g}) is bigger than MAX_ORDER_USDT "
                    f"({self.max_order_usdt:g}), so every buy would be blocked."
                )

        if self.strategy == "grid":
            if self.grid_low <= 0 or self.grid_high <= 0:
                found.append("Grid needs GRID_LOW and GRID_HIGH. Run setup to get a suggested range.")
            elif self.grid_high <= self.grid_low:
                found.append("GRID_HIGH must be above GRID_LOW.")
            elif self.grid_levels < 3 or self.grid_levels > 100:
                found.append("GRID_LEVELS must be between 3 and 100.")
            else:
                step = self.grid_step_pct()
                needed = 2 * self.round_trip_cost_pct
                if step < needed:
                    found.append(
                        f"Grid lines are only {step:.2f}% apart, but one buy+sell costs about "
                        f"{self.round_trip_cost_pct:.2f}%. Use fewer GRID_LEVELS or a wider range "
                        f"so the gap is at least {needed:.2f}%, otherwise fees eat the profit."
                    )
            if self.grid_order_usdt <= 0:
                found.append("GRID_ORDER_USDT must be more than 0.")
            elif self.grid_order_usdt > self.max_order_usdt:
                found.append(
                    f"GRID_ORDER_USDT ({self.grid_order_usdt:g}) is bigger than MAX_ORDER_USDT "
                    f"({self.max_order_usdt:g}), so every buy would be blocked."
                )
            if self.grid_stop_below and self.grid_low and self.grid_stop_below >= self.grid_low:
                found.append("GRID_STOP_BELOW must be under GRID_LOW (or 0 to turn it off).")

        if self.mode in ("demo", "live"):
            if not (self.okx_api_key and self.okx_api_secret and self.okx_api_passphrase):
                found.append(
                    f"MODE={self.mode} needs your OKX API key, secret and passphrase. "
                    "Run setup and it will walk you through getting them."
                )
        if self.mode == "live" and self.live_confirm.strip() != LIVE_CONFIRM_PHRASE:
            found.append(
                "Real-money mode is locked. To unlock it, set "
                f'LIVE_CONFIRM={LIVE_CONFIRM_PHRASE} in your .env file.'
            )
        return found


def _to_number(raw: str, name: str, kind):
    """Turn text from the .env file into a number, with a clear error if it is not one."""
    try:
        return kind(float(raw)) if kind is int else kind(raw)
    except ValueError as exc:
        raise ValueError(f"{name} should be a number, but it is '{raw}'.") from exc


def load_settings(env_path: Path | None = None) -> Settings:
    """Build Settings from the .env file (and real environment variables, which win)."""
    env_path = env_path or PROJECT_DIR / ".env"
    raw = read_env_file(env_path)
    # Real environment variables override the file (handy for services and tests).
    for key in list(Settings.__dataclass_fields__):
        upper = key.upper()
        if upper in os.environ:
            raw[upper] = os.environ[upper]

    settings = Settings()
    for key in Settings.__dataclass_fields__:
        upper = key.upper()
        if upper not in raw or raw[upper] == "":
            continue
        default = getattr(settings, key)
        if isinstance(default, bool):
            value = raw[upper].lower() in ("1", "true", "yes", "on")
        elif isinstance(default, int):
            value = _to_number(raw[upper], upper, int)
        elif isinstance(default, float):
            value = _to_number(raw[upper], upper, float)
        else:
            value = raw[upper].strip()
        setattr(settings, key, value)

    settings.mode = settings.mode.lower()
    settings.strategy = settings.strategy.lower()
    settings.symbol = settings.symbol.upper()
    # Accept "1h" / "4h" / "1d" as well as OKX's own "1H" / "4H" / "1D".
    if settings.candle_bar[-1:] in ("h", "d"):
        settings.candle_bar = settings.candle_bar.upper()
    return settings

"""All settings, read from your .env file. Each one has a safe default, so .env is optional.

To change a setting, edit .env (copy .env.example first), not this file.
There is no setting for a private key on purpose: this version never signs anything.
"""

from __future__ import annotations

import os
import re
from dataclasses import dataclass, field
from decimal import Decimal, InvalidOperation
from pathlib import Path

from eth_utils import is_address, to_checksum_address

# Uniswap V3 WETH/USDC 0.05% pool on Base and its tokens.
# Sourced from dexscreener.com/base/0xd0b5... and tradingstrategy.ai (eth-usdc-fee-5), 2026-11-30.
# The bot also re-checks token0/token1/fee on-chain at startup and refuses to run on a mismatch.
BASE_MAINNET_RPC = "https://mainnet.base.org"
BASE_CHAIN_ID = 8453
WETH_USDC_005_POOL = "0xd0b53D9277642d899DF5C87A3966A349A798F224"
WETH_BASE = "0x4200000000000000000000000000000000000006"
USDC_BASE = "0x833589fCD6eDb6E08f4c7C32D4f71b54bdA02913"


FEEDS = ("base_dex", "okx")
STRATEGIES = ("sma_cross", "calm_trend", "lower_wick")
OKX_DEFAULT_URL = "https://www.okx.com"


class ConfigError(ValueError):
    """Raised when a setting is missing, malformed or unsafe."""


def _dec(env: dict[str, str], key: str, default: str, *, minimum: str | None = "0") -> Decimal:
    """Read a number setting (like MAX_TRADE_USD) from the .env values, or use the default.

    Stops with a clear message if the value is not a number or is below `minimum`.
    """
    raw = env.get(key, default).strip()
    try:
        value = Decimal(raw)
    except InvalidOperation as exc:
        raise ConfigError(f"{key} must be a number, got {raw!r}") from exc
    if not value.is_finite():
        raise ConfigError(f"{key} must be finite, got {raw!r}")
    if minimum is not None and value < Decimal(minimum):
        raise ConfigError(f"{key} must be >= {minimum}, got {raw}")
    return value


def _int(env: dict[str, str], key: str, default: int, *, minimum: int = 1) -> int:
    """Read a whole-number setting (like POLL_SECONDS) from the .env values, or use the default."""
    raw = env.get(key, str(default)).strip()
    try:
        value = int(raw)
    except ValueError as exc:
        raise ConfigError(f"{key} must be an integer, got {raw!r}") from exc
    if value < minimum:
        raise ConfigError(f"{key} must be >= {minimum}, got {value}")
    return value


def _addr(env: dict[str, str], key: str, default: str) -> str:
    """Read a blockchain address setting and check it looks like a real 0x... address."""
    raw = env.get(key, default).strip()
    if not is_address(raw):
        raise ConfigError(f"{key} is not a valid address: {raw!r}")
    return to_checksum_address(raw)


@dataclass(frozen=True)
class Settings:
    # Where prices come from: "base_dex" (Uniswap V3 pool on Base) or "okx" (OKX public spot ticker)
    """Every setting the bot uses, with safe defaults. Change them in your .env file, not here.

    The checks in __post_init__ stop the bot early if a setting does not make sense.
    """

    feed: str = "base_dex"

    # OKX (public market data only; no API key is used or accepted in this version)
    okx_base_url: str = OKX_DEFAULT_URL
    okx_inst_id: str = "ETH-USDT"  # quote is treated as 1 USD
    okx_taker_fee_pct: Decimal = Decimal("0.1")  # [Guess] OKX regular-tier spot taker fee; check your tier

    # Chain and market
    rpc_url: str = BASE_MAINNET_RPC
    chain_id: int = BASE_CHAIN_ID
    pool_address: str = WETH_USDC_005_POOL
    base_token: str = WETH_BASE  # the asset we buy and sell
    quote_token: str = USDC_BASE  # the asset we count money in (treated as 1 USD)
    expected_pool_fee: int = 500  # Uniswap fee units: 500 = 0.05%

    # Loop
    poll_seconds: int = 30
    rpc_timeout_seconds: int = 10

    # Paper account
    starting_cash_usd: Decimal = Decimal(1000)
    slippage_bps: Decimal = Decimal(10)  # [Guess] extra cost on top of the pool fee
    gas_cost_usd: Decimal = Decimal("0.02")  # [Guess] typical Base swap cost; check basescan

    # Risk limits (designed to carry over to a real bot wallet later)
    max_trade_usd: Decimal = Decimal(50)
    max_position_usd: Decimal = Decimal(300)
    daily_loss_limit_usd: Decimal = Decimal(50)
    min_trade_usd: Decimal = Decimal(5)
    max_price_jump_pct: Decimal = Decimal(10)  # ignore a tick that moves more than this

    # Strategy: "sma_cross" (placeholder), "calm_trend" or "lower_wick" (lab candidates; NOT proven)
    strategy: str = "sma_cross"
    calm_lookback_hours: int = 168  # [Guess] middle of the lab's grid (72, 168, 336)
    calm_er_min: Decimal = Decimal("0.2")  # [Guess] middle of the lab's grid (0.1, 0.2, 0.3)
    # lower_wick (the lab's most consistent candidate; NOT proven). The lab picked k=3 (BTC) / 4 (ETH)
    # and hold=24 on both; 3 and 24 are used here. Do not tune these on data you already looked at.
    wick_k: Decimal = Decimal(3)
    wick_hold_hours: int = 24
    sma_fast: int = 5
    sma_slow: int = 20
    target_position_usd: Decimal = Decimal(200)

    # Storage and dashboard
    db_path: Path = field(default_factory=lambda: Path("data") / "autobot.sqlite3")
    dashboard_host: str = "127.0.0.1"
    dashboard_port: int = 8000

    def __post_init__(self) -> None:
        """Check the settings make sense together (for example: one trade can't be bigger than the max position)."""
        if self.strategy not in STRATEGIES:
            raise ConfigError(f"STRATEGY must be one of {', '.join(STRATEGIES)}, got {self.strategy!r}")
        if self.calm_lookback_hours < 2:
            raise ConfigError("CALM_LOOKBACK_HOURS must be at least 2")
        if not 0 < self.calm_er_min < 1:
            raise ConfigError("CALM_ER_MIN must be between 0 and 1 (e.g. 0.2)")
        if self.wick_k <= 0 or self.wick_hold_hours < 1:
            raise ConfigError("WICK_K must be > 0 and WICK_HOLD_HOURS at least 1")
        if self.strategy == "lower_wick" and self.feed != "okx":
            raise ConfigError("STRATEGY=lower_wick needs FEED=okx (it uses OKX's hourly candles)")
        if self.sma_fast >= self.sma_slow:
            raise ConfigError("SMA_FAST must be smaller than SMA_SLOW")
        if self.max_trade_usd <= 0 or self.max_position_usd <= 0:
            raise ConfigError("MAX_TRADE_USD and MAX_POSITION_USD must be > 0")
        if self.max_trade_usd > self.max_position_usd:
            raise ConfigError("MAX_TRADE_USD cannot exceed MAX_POSITION_USD")
        if self.target_position_usd > self.max_position_usd:
            raise ConfigError("TARGET_POSITION_USD cannot exceed MAX_POSITION_USD")
        if self.min_trade_usd > self.max_trade_usd:
            raise ConfigError("MIN_TRADE_USD cannot exceed MAX_TRADE_USD")
        if self.daily_loss_limit_usd <= 0:
            raise ConfigError("DAILY_LOSS_LIMIT_USD must be > 0")
        if self.starting_cash_usd <= 0:
            raise ConfigError("STARTING_CASH_USD must be > 0")
        if self.slippage_bps >= 10_000:
            raise ConfigError("SLIPPAGE_BPS must be below 10000")
        if self.base_token == self.quote_token:
            raise ConfigError("BASE_TOKEN and QUOTE_TOKEN must differ")
        if not self.rpc_url.startswith(("https://", "http://127.0.0.1", "http://localhost")):
            raise ConfigError("RPC_URL must be https (or a local http node)")
        if self.feed not in FEEDS:
            raise ConfigError(f"FEED must be one of {', '.join(FEEDS)}, got {self.feed!r}")
        if not self.okx_base_url.startswith("https://"):
            raise ConfigError("OKX_BASE_URL must start with https://")
        if not re.fullmatch(r"[A-Z0-9]{2,15}-[A-Z0-9]{2,15}", self.okx_inst_id):
            raise ConfigError(f"OKX_INST_ID must look like ETH-USDT, got {self.okx_inst_id!r}")
        if not 0 <= self.okx_taker_fee_pct < 5:
            raise ConfigError("OKX_TAKER_FEE_PCT must be between 0 and 5")
        if self.dashboard_host not in ("127.0.0.1", "localhost"):
            # The dashboard has no login and can flip the kill switch, so it stays on this computer.
            raise ConfigError("DASHBOARD_HOST must be 127.0.0.1 or localhost in this version")

    @property
    def slippage_rate(self) -> Decimal:
        """SLIPPAGE_BPS as a fraction. 1 basis point (bps) = 0.01%, so 10 bps = 0.001."""
        return self.slippage_bps / Decimal(10_000)

    @property
    def pool_fee_rate(self) -> Decimal:
        """The Uniswap pool fee as a fraction: 500 means 0.05%, which is 0.0005."""
        return Decimal(self.expected_pool_fee) / Decimal(1_000_000)

    @property
    def trade_fee_rate(self) -> Decimal:
        """Fee charged as a fraction of notional: the pool fee on the DEX, the taker fee on OKX."""
        return self.okx_taker_fee_pct / 100 if self.feed == "okx" else self.pool_fee_rate

    @property
    def fixed_fee_usd(self) -> Decimal:
        """Flat cost per trade: gas on Base; zero on a centralised exchange."""
        return Decimal(0) if self.feed == "okx" else self.gas_cost_usd

    @property
    def base_symbol(self) -> str:
        """Name of the coin we buy and sell, e.g. ETH or WETH."""
        return self.okx_inst_id.split("-")[0] if self.feed == "okx" else "WETH"

    @property
    def quote_symbol(self) -> str:
        """Name of the coin we count money in, e.g. USDT or USDC (treated as 1 US dollar)."""
        return self.okx_inst_id.split("-")[1] if self.feed == "okx" else "USDC"

    @property
    def market_label(self) -> str:
        """A readable name for the market, shown at the top of the dashboard."""
        if self.feed == "okx":
            return f"{self.okx_inst_id} (OKX spot, prices only)"
        return "WETH/USDC (Uniswap V3 0.05%, Base)"


def load_settings(env: dict[str, str] | None = None, *, dotenv_path: str | Path | None = ".env") -> Settings:
    """Build Settings from a dict (tests) or from os.environ plus an optional .env file."""
    if env is None:
        if dotenv_path is not None and Path(dotenv_path).is_file():
            from dotenv import load_dotenv

            load_dotenv(dotenv_path, override=False)
        env = dict(os.environ)

    mode = env.get("TRADING_MODE", "paper").strip().lower()
    if mode != "paper":
        raise ConfigError(
            f"TRADING_MODE={mode!r} is not supported. This version only paper trades and never signs transactions."
        )

    feed = env.get("FEED", "base_dex").strip().lower()
    strategy = env.get("STRATEGY", "sma_cross").strip().lower()
    # Each price source and strategy gets its own database by default, so their histories never mix.
    # e.g. data/autobot.sqlite3, data/autobot-okx.sqlite3, data/autobot-okx-calm_trend.sqlite3
    db_name = "autobot" + ("-okx" if feed == "okx" else "") + ("" if strategy == "sma_cross" else f"-{strategy}")
    default_db = Path("data") / f"{db_name}.sqlite3"
    return Settings(
        feed=feed,
        okx_base_url=env.get("OKX_BASE_URL", OKX_DEFAULT_URL).strip().rstrip("/"),
        okx_inst_id=env.get("OKX_INST_ID", "ETH-USDT").strip().upper(),
        okx_taker_fee_pct=_dec(env, "OKX_TAKER_FEE_PCT", "0.1"),
        rpc_url=env.get("RPC_URL", BASE_MAINNET_RPC).strip(),
        chain_id=_int(env, "CHAIN_ID", BASE_CHAIN_ID),
        pool_address=_addr(env, "POOL_ADDRESS", WETH_USDC_005_POOL),
        base_token=_addr(env, "BASE_TOKEN", WETH_BASE),
        quote_token=_addr(env, "QUOTE_TOKEN", USDC_BASE),
        expected_pool_fee=_int(env, "EXPECTED_POOL_FEE", 500, minimum=0),
        poll_seconds=_int(env, "POLL_SECONDS", 30),
        rpc_timeout_seconds=_int(env, "RPC_TIMEOUT_SECONDS", 10),
        starting_cash_usd=_dec(env, "STARTING_CASH_USD", "1000"),
        # [Guess] DEX price impact for ~$50 vs. crossing half the spread on a deep CEX book.
        slippage_bps=_dec(env, "SLIPPAGE_BPS", "2" if feed == "okx" else "10"),
        gas_cost_usd=_dec(env, "GAS_COST_USD", "0.02"),
        max_trade_usd=_dec(env, "MAX_TRADE_USD", "50"),
        max_position_usd=_dec(env, "MAX_POSITION_USD", "300"),
        daily_loss_limit_usd=_dec(env, "DAILY_LOSS_LIMIT_USD", "50"),
        min_trade_usd=_dec(env, "MIN_TRADE_USD", "5"),
        max_price_jump_pct=_dec(env, "MAX_PRICE_JUMP_PCT", "10"),
        strategy=strategy,
        calm_lookback_hours=_int(env, "CALM_LOOKBACK_HOURS", 168),
        calm_er_min=_dec(env, "CALM_ER_MIN", "0.2"),
        wick_k=_dec(env, "WICK_K", "3"),
        wick_hold_hours=_int(env, "WICK_HOLD_HOURS", 24),
        sma_fast=_int(env, "SMA_FAST", 5),
        sma_slow=_int(env, "SMA_SLOW", 20),
        target_position_usd=_dec(env, "TARGET_POSITION_USD", "200"),
        db_path=Path(env.get("DB_PATH", str(default_db))),
        dashboard_host=env.get("DASHBOARD_HOST", "127.0.0.1").strip(),
        dashboard_port=_int(env, "DASHBOARD_PORT", 8000),
    )

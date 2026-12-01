"""Where prices come from. Everything here only READS data; nothing is ever sent or signed.

Three sources:
- UniswapV3PoolFeed: reads the WETH/USDC price straight from a Uniswap pool on the Base blockchain.
- OkxTickerFeed: reads the ETH-USDT price from the OKX exchange's public website API (no key).
- SimulatedFeed: made-up prices for demos and tests.
"""

from __future__ import annotations

import json
import random
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from datetime import datetime, timezone
from decimal import Decimal, getcontext
from fractions import Fraction
from typing import Any, Protocol

from eth_abi import decode
from eth_utils import to_checksum_address

getcontext().prec = 50

# Function selectors (first 4 bytes of keccak256 of the signature), verified with eth_utils.keccak.
SEL_SLOT0 = "0x3850c7bd"
SEL_TOKEN0 = "0x0dfe1681"
SEL_TOKEN1 = "0xd21220a7"
SEL_FEE = "0xddca3f43"
SEL_DECIMALS = "0x313ce567"

Q192 = 2**192


class PriceFeedError(RuntimeError):
    """The feed could not produce a trustworthy price this time. Safe to retry."""


class PoolMismatchError(RuntimeError):
    """The pool on-chain is not the market we were configured for. Not safe to retry."""


@dataclass(frozen=True)
class PriceTick:
    """One price reading: when, how much (quote coin per 1 base coin), and where it came from."""

    ts: datetime
    price: Decimal  # quote token per 1 base token, e.g. USDC per WETH
    source: str


class PriceFeed(Protocol):
    """The shape every price source follows: `verify()` checks it, `latest()` returns a price."""

    source_name: str

    def verify(self) -> str:
        """Check the feed is pointed at the right market. Returns a human-readable description."""

    def latest(self) -> PriceTick:
        """Return the current price or raise PriceFeedError."""


def now_utc() -> datetime:
    """The current time in UTC (the same everywhere in the world)."""
    return datetime.now(timezone.utc)


def sqrt_price_x96_to_price(sqrt_price_x96: int, decimals0: int, decimals1: int) -> Fraction:
    """Price of token0 in units of token1, adjusted for token decimals.

    Uniswap V3 stores sqrt(token1_raw / token0_raw) * 2**96. Squaring and dividing by 2**192
    gives raw units; multiplying by 10**(decimals0 - decimals1) converts to whole tokens.
    Exact rational arithmetic, so no float rounding.
    """
    if sqrt_price_x96 <= 0:
        raise PriceFeedError("pool sqrtPriceX96 is zero; pool is not initialised")
    raw = Fraction(sqrt_price_x96 * sqrt_price_x96, Q192)
    return raw * Fraction(10) ** (decimals0 - decimals1)


def fraction_to_decimal(value: Fraction) -> Decimal:
    """Convert an exact fraction (like 1/3) into a Decimal number."""
    return Decimal(value.numerator) / Decimal(value.denominator)


class JsonRpcClient:
    """Minimal JSON-RPC over HTTPS. Only read methods are allowed through."""

    ALLOWED_METHODS = frozenset({"eth_call", "eth_chainId", "eth_blockNumber"})

    def __init__(self, url: str, timeout: float = 10.0) -> None:
        """Remember which blockchain node (RPC_URL) to ask and how long to wait."""
        self.url = url
        self.timeout = timeout
        self._next_id = 1

    def request(self, method: str, params: list[Any]) -> Any:
        """Send one read-only question to the blockchain node and return its answer.

        Only reading is allowed: anything that could send a transaction is refused.
        """
        if method not in self.ALLOWED_METHODS:
            raise PermissionError(f"RPC method {method} is not allowed in paper mode")
        body = json.dumps({"jsonrpc": "2.0", "id": self._next_id, "method": method, "params": params}).encode()
        self._next_id += 1
        req = urllib.request.Request(
            self.url,
            data=body,
            headers={"Content-Type": "application/json", "User-Agent": "autobot-paper/0.1"},
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                payload = json.loads(resp.read().decode())
        except (urllib.error.URLError, TimeoutError, OSError, json.JSONDecodeError) as exc:
            raise PriceFeedError(f"RPC {method} failed: {exc}") from exc
        if not isinstance(payload, dict):
            raise PriceFeedError(f"RPC {method} returned a non-object response")
        if payload.get("error"):
            raise PriceFeedError(f"RPC {method} error: {payload['error']}")
        if "result" not in payload:
            raise PriceFeedError(f"RPC {method} returned no result")
        return payload["result"]

    def eth_call(self, to: str, data: str) -> bytes:
        """Read data from a smart contract (free, nothing is sent or signed)."""
        result = self.request("eth_call", [{"to": to, "data": data}, "latest"])
        if not isinstance(result, str) or not result.startswith("0x"):
            raise PriceFeedError(f"eth_call to {to} returned {result!r}")
        raw = bytes.fromhex(result[2:])
        if not raw:
            raise PriceFeedError(f"eth_call to {to} returned empty data (wrong address or chain?)")
        return raw

    def chain_id(self) -> int:
        """Which blockchain the node is on (Base is 8453)."""
        return int(self.request("eth_chainId", []), 16)


class UniswapV3PoolFeed:
    """Reads the mid price from a Uniswap V3 pool's slot0. One eth_call per tick."""

    source_name = "uniswap-v3"

    def __init__(
        self,
        rpc: JsonRpcClient,
        pool: str,
        base_token: str,
        quote_token: str,
        expected_fee: int,
        expected_chain_id: int,
    ) -> None:
        """Remember which pool and coins to check. Nothing is read until verify() or latest()."""
        self.rpc = rpc
        self.pool = to_checksum_address(pool)
        self.base_token = to_checksum_address(base_token)
        self.quote_token = to_checksum_address(quote_token)
        self.expected_fee = expected_fee
        self.expected_chain_id = expected_chain_id
        self._base_is_token0: bool | None = None
        self._dec0: int | None = None
        self._dec1: int | None = None

    def _call_uint(self, to: str, selector: str) -> int:
        """Read a number from a contract function, e.g. the pool fee."""
        (value,) = decode(["uint256"], self.rpc.eth_call(to, selector))
        return int(value)

    def _call_address(self, to: str, selector: str) -> str:
        """Read an address from a contract function, e.g. which coin is token0."""
        (value,) = decode(["address"], self.rpc.eth_call(to, selector))
        return to_checksum_address(value)

    def verify(self) -> str:
        """Check the chain, the pool's two coins, its fee and decimals match the settings.

        If anything differs, the bot refuses to start rather than trade on the wrong market.
        """
        chain = self.rpc.chain_id()
        if chain != self.expected_chain_id:
            raise PoolMismatchError(f"RPC is on chain {chain}, expected {self.expected_chain_id}")
        token0 = self._call_address(self.pool, SEL_TOKEN0)
        token1 = self._call_address(self.pool, SEL_TOKEN1)
        fee = self._call_uint(self.pool, SEL_FEE)
        if {token0, token1} != {self.base_token, self.quote_token}:
            raise PoolMismatchError(
                f"pool {self.pool} holds {token0}/{token1}, expected {self.base_token}/{self.quote_token}"
            )
        if fee != self.expected_fee:
            raise PoolMismatchError(f"pool fee is {fee}, expected {self.expected_fee}")
        dec0 = self._call_uint(token0, SEL_DECIMALS)
        dec1 = self._call_uint(token1, SEL_DECIMALS)
        if not (0 <= dec0 <= 36 and 0 <= dec1 <= 36):
            raise PoolMismatchError(f"implausible token decimals {dec0}/{dec1}")
        self._base_is_token0 = token0 == self.base_token
        self._dec0, self._dec1 = dec0, dec1
        return f"chain {chain}, pool {self.pool}, token0 {token0} ({dec0} dp), token1 {token1} ({dec1} dp), fee {fee}"

    def latest(self) -> PriceTick:
        """Read the pool's current price (from its 'slot0' data) and turn it into USDC per WETH."""
        if self._base_is_token0 is None or self._dec0 is None or self._dec1 is None:
            self.verify()
        assert self._dec0 is not None and self._dec1 is not None
        data = self.rpc.eth_call(self.pool, SEL_SLOT0)
        # slot0 returns 7 words; we only need the first (uint160 sqrtPriceX96).
        if len(data) < 32:
            raise PriceFeedError("slot0 returned too little data")
        sqrt_price_x96 = int.from_bytes(data[:32], "big")
        price0_in_1 = sqrt_price_x96_to_price(sqrt_price_x96, self._dec0, self._dec1)
        price = price0_in_1 if self._base_is_token0 else 1 / price0_in_1
        return PriceTick(ts=now_utc(), price=fraction_to_decimal(price), source=self.source_name)


class SimulatedFeed:
    """Random-walk prices for offline demos and tests. Clearly labelled 'simulated' everywhere."""

    source_name = "simulated"

    def __init__(self, start: Decimal = Decimal(3000), vol_pct: float = 0.4, seed: int | None = None) -> None:
        """Start fake prices at `start`, moving randomly by about `vol_pct` percent per step."""
        self.price = start
        self.vol = vol_pct / 100
        self.rng = random.Random(seed)

    def verify(self) -> str:
        """Nothing to check for fake prices."""
        return "simulated random-walk feed (no network)"

    def latest(self) -> PriceTick:
        """Make up the next fake price (a small random move from the last one)."""
        shock = Decimal(str(self.rng.gauss(0, self.vol)))
        self.price = max(Decimal("0.01"), self.price * (1 + shock))
        return PriceTick(ts=now_utc(), price=self.price.quantize(Decimal("0.000001")), source=self.source_name)


class OkxTickerFeed:
    """Mid price from OKX's public spot ticker (GET /api/v5/market/ticker). No API key, read-only.

    Response shape: {"code": "0", "msg": "", "data": [{"instId": "ETH-USDT", "last": "...",
    "bidPx": "...", "askPx": "...", "ts": "<ms since epoch>", ...}]}
    """

    source_name = "okx"
    MAX_AGE_SECONDS = 120

    def __init__(self, base_url: str, inst_id: str, timeout: float = 10.0) -> None:
        """Remember the OKX address and market (e.g. ETH-USDT). No account or key is needed."""
        self.base_url = base_url.rstrip("/")
        self.inst_id = inst_id
        self.timeout = timeout

    def _get_ticker(self) -> dict[str, Any]:
        """Ask OKX's public website API for the latest ticker and return its data row."""
        query = urllib.parse.urlencode({"instId": self.inst_id})
        req = urllib.request.Request(
            f"{self.base_url}/api/v5/market/ticker?{query}",
            headers={"Accept": "application/json", "User-Agent": "autobot-paper/0.1"},
            method="GET",
        )
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                payload = json.loads(resp.read().decode())
        except urllib.error.HTTPError as exc:
            raise PriceFeedError(f"OKX ticker HTTP {exc.code}") from exc
        except (urllib.error.URLError, TimeoutError, OSError, json.JSONDecodeError) as exc:
            raise PriceFeedError(f"OKX ticker request failed: {exc}") from exc
        return self._parse(payload)

    def _parse(self, payload: Any) -> dict[str, Any]:
        """Check OKX's answer is a success (code '0') and pull out the ticker row."""
        if not isinstance(payload, dict):
            raise PriceFeedError("OKX returned a non-object response")
        if str(payload.get("code")) != "0":
            raise PriceFeedError(f"OKX error {payload.get('code')}: {payload.get('msg')}")
        data = payload.get("data")
        if not isinstance(data, list) or not data or not isinstance(data[0], dict):
            raise PriceFeedError("OKX returned no ticker data")
        return data[0]

    @staticmethod
    def _dec(row: dict[str, Any], key: str) -> Decimal:
        """Read one number from the ticker row; returns 0 if it is missing or not a number."""
        try:
            value = Decimal(str(row.get(key, "")))
        except ArithmeticError:
            return Decimal(0)
        return value if value.is_finite() else Decimal(0)

    def verify(self) -> str:
        """Check OKX answers for the right market (spot ETH-USDT, not futures) and print the price."""
        row = self._get_ticker()
        if row.get("instId") != self.inst_id:
            raise PoolMismatchError(f"OKX answered for {row.get('instId')!r}, expected {self.inst_id!r}")
        if row.get("instType") not in (None, "SPOT"):
            raise PoolMismatchError(f"{self.inst_id} is {row.get('instType')}, expected SPOT")
        tick = self._to_tick(row)
        return f"OKX {self.base_url} {self.inst_id} spot, mid {tick.price}"

    def _to_tick(self, row: dict[str, Any]) -> PriceTick:
        """Turn a ticker row into a price: the middle of best buy and best sell.

        Refuses prices older than 2 minutes, so the bot never trades on stale data.
        """
        bid, ask, last = self._dec(row, "bidPx"), self._dec(row, "askPx"), self._dec(row, "last")
        if bid > 0 and ask > 0 and ask >= bid:
            price = (bid + ask) / 2
        elif last > 0:
            price = last
        else:
            raise PriceFeedError(f"OKX ticker for {self.inst_id} has no usable price")
        try:
            ts = datetime.fromtimestamp(int(row["ts"]) / 1000, tz=timezone.utc)
        except (KeyError, ValueError, TypeError, OverflowError) as exc:
            raise PriceFeedError("OKX ticker has no valid timestamp") from exc
        age = (now_utc() - ts).total_seconds()
        if age > self.MAX_AGE_SECONDS:
            raise PriceFeedError(f"OKX ticker is {age:.0f}s old; refusing a stale price")
        return PriceTick(ts=now_utc(), price=price, source=self.source_name)

    def latest(self) -> PriceTick:
        """Fetch and return the current OKX mid price."""
        return self._to_tick(self._get_ticker())

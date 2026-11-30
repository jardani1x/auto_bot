"""Price feeds. Everything here is read-only: eth_call and eth_chainId, never a transaction."""

from __future__ import annotations

import json
import random
import urllib.error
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
    ts: datetime
    price: Decimal  # quote token per 1 base token, e.g. USDC per WETH
    source: str


class PriceFeed(Protocol):
    source_name: str

    def verify(self) -> str:
        """Check the feed is pointed at the right market. Returns a human-readable description."""

    def latest(self) -> PriceTick:
        """Return the current price or raise PriceFeedError."""


def now_utc() -> datetime:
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
    return Decimal(value.numerator) / Decimal(value.denominator)


class JsonRpcClient:
    """Minimal JSON-RPC over HTTPS. Only read methods are allowed through."""

    ALLOWED_METHODS = frozenset({"eth_call", "eth_chainId", "eth_blockNumber"})

    def __init__(self, url: str, timeout: float = 10.0) -> None:
        self.url = url
        self.timeout = timeout
        self._next_id = 1

    def request(self, method: str, params: list[Any]) -> Any:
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
        result = self.request("eth_call", [{"to": to, "data": data}, "latest"])
        if not isinstance(result, str) or not result.startswith("0x"):
            raise PriceFeedError(f"eth_call to {to} returned {result!r}")
        raw = bytes.fromhex(result[2:])
        if not raw:
            raise PriceFeedError(f"eth_call to {to} returned empty data (wrong address or chain?)")
        return raw

    def chain_id(self) -> int:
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
        (value,) = decode(["uint256"], self.rpc.eth_call(to, selector))
        return int(value)

    def _call_address(self, to: str, selector: str) -> str:
        (value,) = decode(["address"], self.rpc.eth_call(to, selector))
        return to_checksum_address(value)

    def verify(self) -> str:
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
        self.price = start
        self.vol = vol_pct / 100
        self.rng = random.Random(seed)

    def verify(self) -> str:
        return "simulated random-walk feed (no network)"

    def latest(self) -> PriceTick:
        shock = Decimal(str(self.rng.gauss(0, self.vol)))
        self.price = max(Decimal("0.01"), self.price * (1 + shock))
        return PriceTick(ts=now_utc(), price=self.price.quantize(Decimal("0.000001")), source=self.source_name)

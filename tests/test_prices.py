from __future__ import annotations

from decimal import Decimal
from fractions import Fraction
from math import isqrt

import pytest
from eth_abi import encode

from autobot.config import USDC_BASE, WETH_BASE, WETH_USDC_005_POOL
from autobot.prices import (
    SEL_DECIMALS,
    SEL_FEE,
    SEL_SLOT0,
    SEL_TOKEN0,
    SEL_TOKEN1,
    JsonRpcClient,
    PoolMismatchError,
    PriceFeedError,
    UniswapV3PoolFeed,
    sqrt_price_x96_to_price,
)


def sqrt_x96_for(price_token0_in_token1: Fraction, dec0: int, dec1: int) -> int:
    """Inverse of the formula, computed independently: sqrtPriceX96 = sqrt(raw_ratio) * 2**96."""
    raw = price_token0_in_token1 * Fraction(10) ** (dec1 - dec0)
    return isqrt(raw.numerator * 2**192 // raw.denominator)


def test_price_math_weth_usdc():
    # 3000 USDC per WETH, WETH token0 (18 dp), USDC token1 (6 dp).
    sp = sqrt_x96_for(Fraction(3000), 18, 6)
    price = sqrt_price_x96_to_price(sp, 18, 6)
    assert abs(float(price) - 3000) < 1e-6


def test_price_math_known_value():
    # sqrtPriceX96 = 2**96 means raw ratio 1; with equal decimals price is exactly 1.
    assert sqrt_price_x96_to_price(2**96, 18, 18) == 1
    # Raw ratio 1 with 18 vs 6 decimals means 1e12 whole token1 per token0.
    assert sqrt_price_x96_to_price(2**96, 18, 6) == 10**12


def test_zero_sqrt_price_rejected():
    with pytest.raises(PriceFeedError):
        sqrt_price_x96_to_price(0, 18, 6)


class FakeRpc(JsonRpcClient):
    def __init__(self, token0, token1, fee=500, chain=8453, sqrt_price=None, dec=None):
        super().__init__("https://example.invalid")
        self.token0, self.token1, self.fee, self.chain = token0, token1, fee, chain
        self.dec = dec or {WETH_BASE.lower(): 18, USDC_BASE.lower(): 6}
        self.sqrt_price = sqrt_price

    def request(self, method, params):
        if method == "eth_chainId":
            return hex(self.chain)
        assert method == "eth_call"
        call = params[0]
        to, data = call["to"].lower(), call["data"]
        if data == SEL_TOKEN0:
            out = encode(["address"], [self.token0])
        elif data == SEL_TOKEN1:
            out = encode(["address"], [self.token1])
        elif data == SEL_FEE:
            out = encode(["uint24"], [self.fee])
        elif data == SEL_DECIMALS:
            out = encode(["uint8"], [self.dec[to]])
        elif data == SEL_SLOT0:
            out = encode(
                ["uint160", "int24", "uint16", "uint16", "uint16", "uint8", "bool"],
                [self.sqrt_price, 0, 0, 0, 0, 0, True],
            )
        else:
            raise AssertionError(data)
        return "0x" + out.hex()


def make_feed(rpc):
    return UniswapV3PoolFeed(rpc, WETH_USDC_005_POOL, WETH_BASE, USDC_BASE, 500, 8453)


def test_feed_reads_price_base_is_token0():
    sp = sqrt_x96_for(Fraction(3123), 18, 6)
    feed = make_feed(FakeRpc(WETH_BASE, USDC_BASE, sqrt_price=sp))
    assert "fee 500" in feed.verify()
    assert abs(feed.latest().price - Decimal(3123)) < Decimal("0.000001")


def test_feed_inverts_when_base_is_token1():
    # Pool ordered USDC/WETH: token0 = USDC (6 dp), token1 = WETH (18 dp). Price of USDC in WETH = 1/2500.
    sp = sqrt_x96_for(Fraction(1, 2500), 6, 18)
    feed = make_feed(FakeRpc(USDC_BASE, WETH_BASE, sqrt_price=sp))
    feed.verify()
    assert abs(feed.latest().price - Decimal(2500)) < Decimal("0.0001")


@pytest.mark.parametrize(
    "kwargs, match",
    [
        ({"chain": 1}, "chain"),
        ({"fee": 3000}, "fee"),
        ({"token1": "0x0000000000000000000000000000000000000001"}, "holds"),
    ],
)
def test_feed_refuses_wrong_market(kwargs, match):
    args = {"token0": WETH_BASE, "token1": USDC_BASE, "sqrt_price": 2**96}
    args.update(kwargs)
    with pytest.raises(PoolMismatchError, match=match):
        make_feed(FakeRpc(**args)).verify()


def test_rpc_refuses_write_methods():
    rpc = JsonRpcClient("https://example.invalid")
    for m in ("eth_sendRawTransaction", "eth_sendTransaction", "eth_sign", "personal_sign"):
        with pytest.raises(PermissionError):
            rpc.request(m, [])

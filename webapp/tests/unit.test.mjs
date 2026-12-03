// unit.test.mjs - checks the maths and message building in swap.js.
// Run:  cd webapp/tests && npm install && npm test     (needs Node 18+)
import test from "node:test";
import assert from "node:assert/strict";
import { createRequire } from "node:module";

const require = createRequire(import.meta.url);
globalThis.ethers = require("ethers");
globalThis.window = globalThis; // config.js writes to window.*
require("../config.js");
const S = require("../swap.js");
const { ethers } = globalThis;

const USER = "0x1111111111111111111111111111111111111111";
const NET = globalThis.window.AUTOBOT_CONFIG.networks["base-sepolia"];

test("parseAmount reads normal amounts exactly", () => {
  assert.equal(S.parseAmount("1", 18), 10n ** 18n);
  assert.equal(S.parseAmount("0.05", 6), 50000n);
  assert.equal(S.parseAmount(".5", 6), 500000n);
  assert.equal(S.parseAmount(" 2.000001 ", 6), 2000001n);
});

test("parseAmount: a lone comma is a decimal point, thousands separators are refused", () => {
  assert.equal(S.parseAmount("0,5", 6), 500000n);
  assert.equal(S.parseAmount("12,25", 6), 12250000n);
  for (const unclear of ["1,000", "1,000.5", "1,2,3", "10,000"]) {
    assert.throws(() => S.parseAmount(unclear, 6), /Unclear amount/, unclear);
  }
});

test("parseAmount refuses bad input with a plain message", () => {
  for (const bad of ["", "abc", "-1", "0", "0.0", "1e3", "1.2.3", ".", "0.0000001"]) {
    assert.throws(() => S.parseAmount(bad, 6), Error, "should refuse: " + JSON.stringify(bad));
  }
});

test("applySlippage takes the right percentage off and rounds down", () => {
  assert.equal(S.applySlippage(1000n, 50), 995n);
  assert.equal(S.applySlippage(1000n, 0), 1000n);
  assert.equal(S.applySlippage(999n, 100), 989n); // 989.01 rounds down
  assert.throws(() => S.applySlippage(1000n, -1));
  assert.throws(() => S.applySlippage(1000n, 6000));
});

test("priceImpactBps compares big vs tiny trade prices", () => {
  // tiny: 1 in -> 100 out. big: 1000 in -> 99000 out (1% worse) -> 100 bps.
  assert.equal(S.priceImpactBps(1n, 100n, 1000n, 99000n), 100);
  // A better-than-tiny price is shown as 0, never negative.
  assert.equal(S.priceImpactBps(1n, 100n, 1000n, 101000n), 0);
  assert.equal(S.priceImpactBps(0n, 100n, 1000n, 1n), null);
});

test("formatAmount rounds down and adds thousands commas", () => {
  assert.equal(S.formatAmount(1234567891n, 6, 2), "1,234.56");
  assert.equal(S.formatAmount(10n ** 18n, 18, 4), "1");
  assert.equal(S.formatAmount(0n, 6, 2), "0");
});

test("sell = ETH in: sends ETH value and pays USDC straight to the user", () => {
  const amountIn = ethers.parseEther("0.01");
  const tx = S.buildSwapTx({ side: "sell", net: NET, amountIn, minOut: 25_000_000n, fee: 500, user: USER, deadline: 1_900_000_000 });
  assert.equal(tx.to, NET.uniswap.swapRouter02);
  assert.equal(tx.value, amountIn);
  const iface = new ethers.Interface(S.ROUTER_ABI);
  const outer = iface.parseTransaction({ data: tx.data });
  assert.equal(outer.signature, "multicall(uint256,bytes[])");
  assert.equal(outer.args[0], 1_900_000_000n);
  assert.equal(outer.args[1].length, 1);
  const inner = iface.parseTransaction({ data: outer.args[1][0] });
  const p = inner.args[0];
  assert.equal(inner.name, "exactInputSingle");
  assert.equal(p.tokenIn, NET.weth);
  assert.equal(p.tokenOut, NET.usdc.address);
  assert.equal(p.recipient, USER);
  assert.equal(p.amountIn, amountIn);
  assert.equal(p.amountOutMinimum, 25_000_000n);
  assert.equal(p.fee, 500n);
});

test("buy = USDC in: router keeps WETH, then unwraps it to ETH for the user", () => {
  const tx = S.buildSwapTx({ side: "buy", net: NET, amountIn: 30_000_000n, minOut: 10n ** 16n, fee: 3000, user: USER, deadline: 1_900_000_000 });
  assert.equal(tx.value, 0n);
  const iface = new ethers.Interface(S.ROUTER_ABI);
  const outer = iface.parseTransaction({ data: tx.data });
  assert.equal(outer.args[1].length, 2);
  const swap = iface.parseTransaction({ data: outer.args[1][0] });
  assert.equal(swap.args[0].recipient, S.ROUTER_KEEPS_IT);
  assert.equal(swap.args[0].tokenOut, NET.weth);
  const unwrap = iface.parseTransaction({ data: outer.args[1][1] });
  assert.equal(unwrap.signature, "unwrapWETH9(uint256,address)");
  assert.equal(unwrap.args[0], 10n ** 16n);
  assert.equal(unwrap.args[1], USER);
});

test("buildSwapTx refuses obviously wrong input", () => {
  const base = { side: "buy", net: NET, amountIn: 1n, minOut: 1n, fee: 500, user: USER, deadline: 1 };
  assert.throws(() => S.buildSwapTx({ ...base, user: "0x123" }));
  assert.throws(() => S.buildSwapTx({ ...base, amountIn: 0n }));
  assert.throws(() => S.buildSwapTx({ ...base, minOut: 0n }));
  assert.throws(() => S.buildSwapTx({ ...base, side: "hold" }));
});

test("metamaskDeepLink keeps host, path and query", () => {
  assert.equal(S.metamaskDeepLink("https://me.example.io/swap/?x=1"), "https://metamask.app.link/dapp/me.example.io/swap/?x=1");
});

test("parseCandles: Coinbase and OKX come back oldest-first, clean", () => {
  const cb = S.parseCandles("coinbase", [[200, 9, 12, 10, 11, 5], [100, 8, 11, 9, 10, 5], [100, 8, 11, 9, 10, 5]]);
  assert.deepEqual(cb.map((c) => c.time), [100, 200]);
  assert.deepEqual(cb[1], { time: 200, low: 9, high: 12, open: 10, close: 11 });
  const okx = S.parseCandles("okx", { code: "0", data: [["2000", "10", "12", "9", "11", "1"], ["1000", "9", "11", "8", "10", "1"]] });
  assert.deepEqual(okx.map((c) => c.time), [1, 2]);
  assert.throws(() => S.parseCandles("okx", { code: "50011", msg: "rate limit" }));
});

test("config: every address is a valid checksummed address", () => {
  for (const [key, n] of Object.entries(globalThis.window.AUTOBOT_CONFIG.networks)) {
    for (const a of [n.uniswap.quoterV2, n.uniswap.swapRouter02, n.weth, n.usdc.address]) {
      assert.equal(ethers.getAddress(a), a, key + " address not checksummed: " + a);
    }
  }
});

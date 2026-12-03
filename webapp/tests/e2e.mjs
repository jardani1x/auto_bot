// e2e.mjs - end-to-end test: real Uniswap v3 contracts on a private test chain,
// driven through the real web page in a headless browser.
//
// What it proves: the exact transactions the page builds really swap coins on
// the real Uniswap code (SwapRouter02 + QuoterV2), the approve step works, the
// slippage minimum is enforced on-chain, and the real-money guards block trades.
//
// Needs (developer machine only, NOT needed to use the app):
//   npm install (in this folder), Playwright with Chromium, and a local chain:
//   npx hardhat node --port 8545      (in another terminal)
// Then:  npm run e2e
import { createRequire } from "node:module";
import { spawn } from "node:child_process";
import fs from "node:fs";
import os from "node:os";
import path from "node:path";
import assert from "node:assert/strict";
import { fileURLToPath } from "node:url";

const require = createRequire(import.meta.url);
const { ethers } = require("ethers");
globalThis.ethers = ethers; // swap.js looks for it here
const solc = require("solc");
const { chromium } = require("playwright");

const HERE = path.dirname(fileURLToPath(import.meta.url));
const APP = path.resolve(HERE, "..");
const RPC = process.env.E2E_RPC || "http://127.0.0.1:8545";
const PORT = 8099;

// Load a compiled contract (ABI + bytecode) shipped inside the Uniswap npm packages.
function artifact(rel) {
  const j = require(rel);
  return { abi: j.abi, bytecode: j.bytecode || (j.evm && j.evm.bytecode.object) };
}

// Compile a tiny 6-decimal "USDC" token so the test chain has one.
function compileUsdc() {
  const src = `// SPDX-License-Identifier: MIT
  pragma solidity 0.8.20;
  contract TestUSDC {
    string public constant name = "USD Coin"; string public constant symbol = "USDC"; uint8 public constant decimals = 6;
    uint256 public totalSupply; mapping(address => uint256) public balanceOf; mapping(address => mapping(address => uint256)) public allowance;
    event Transfer(address indexed from, address indexed to, uint256 value); event Approval(address indexed owner, address indexed spender, uint256 value);
    function mint(address to, uint256 v) external { totalSupply += v; balanceOf[to] += v; emit Transfer(address(0), to, v); }
    function approve(address s, uint256 v) external returns (bool) { allowance[msg.sender][s] = v; emit Approval(msg.sender, s, v); return true; }
    function transfer(address to, uint256 v) external returns (bool) { _move(msg.sender, to, v); return true; }
    function transferFrom(address f, address to, uint256 v) external returns (bool) {
      uint256 a = allowance[f][msg.sender]; require(a >= v, "allowance"); if (a != type(uint256).max) allowance[f][msg.sender] = a - v; _move(f, to, v); return true; }
    function _move(address f, address to, uint256 v) internal { require(balanceOf[f] >= v, "balance"); balanceOf[f] -= v; balanceOf[to] += v; emit Transfer(f, to, v); }
  }`;
  const out = JSON.parse(solc.compile(JSON.stringify({
    language: "Solidity", sources: { "u.sol": { content: src } },
    settings: { optimizer: { enabled: true, runs: 200 }, outputSelection: { "*": { "*": ["abi", "evm.bytecode.object"] } } },
  })));
  const c = out.contracts["u.sol"].TestUSDC;
  return { abi: c.abi, bytecode: c.evm.bytecode.object };
}

// Whole-number square root for BigInt (used for the pool's starting price).
function bigSqrt(n) {
  if (n < 2n) return n;
  let x = n, y = (x + 1n) / 2n;
  while (y < x) { x = y; y = (x + n / x) / 2n; }
  return x;
}

// Deploy WETH, USDC, the Uniswap v3 factory, position manager, SwapRouter02
// and QuoterV2, then create a WETH/USDC 0.05% pool at 3000 USDC per ETH.
async function deployUniswap(signer) {
  const deploy = async (a, ...args) => { const f = new ethers.ContractFactory(a.abi, a.bytecode, signer); const c = await f.deploy(...args); await c.waitForDeployment(); return c; };
  const weth = await deploy(artifact("@uniswap/v2-periphery/build/WETH9.json"));
  const usdc = await deploy(compileUsdc());
  const factory = await deploy(artifact("@uniswap/v3-core/artifacts/contracts/UniswapV3Factory.sol/UniswapV3Factory.json"));
  const W = await weth.getAddress(), U = await usdc.getAddress(), F = await factory.getAddress();
  const npm = await deploy(artifact("@uniswap/v3-periphery/artifacts/contracts/NonfungiblePositionManager.sol/NonfungiblePositionManager.json"), F, W, ethers.ZeroAddress);
  const N = await npm.getAddress();
  const router = await deploy(artifact("@uniswap/swap-router-contracts/artifacts/contracts/SwapRouter02.sol/SwapRouter02.json"), ethers.ZeroAddress, F, N, W);
  const quoter = await deploy(artifact("@uniswap/swap-router-contracts/artifacts/contracts/lens/QuoterV2.sol/QuoterV2.json"), F, W);

  // Pool price is token1 per token0 in base units, as sqrt(price) * 2^96.
  const me = await signer.getAddress();
  const [t0, t1] = BigInt(W) < BigInt(U) ? [W, U] : [U, W];
  const wethIs0 = t0 === W;
  const num = wethIs0 ? 3000n * 10n ** 6n : 10n ** 18n; // token1 amount
  const den = wethIs0 ? 10n ** 18n : 3000n * 10n ** 6n; // per token0 amount
  const sqrtPriceX96 = bigSqrt((num << 192n) / den);
  await (await npm.createAndInitializePoolIfNecessary(t0, t1, 500, sqrtPriceX96)).wait();

  await (await usdc.mint(me, 10_000_000n * 10n ** 6n)).wait();
  await (await weth.deposit({ value: ethers.parseEther("200") })).wait();
  await (await weth.approve(N, ethers.MaxUint256)).wait();
  await (await usdc.approve(N, ethers.MaxUint256)).wait();
  const amt0 = wethIs0 ? ethers.parseEther("100") : 300_000n * 10n ** 6n;
  const amt1 = wethIs0 ? 300_000n * 10n ** 6n : ethers.parseEther("100");
  await (await npm.mint({ token0: t0, token1: t1, fee: 500, tickLower: -887270, tickUpper: 887270,
    amount0Desired: amt0, amount1Desired: amt1, amount0Min: 0, amount1Min: 0, recipient: me, deadline: 2n ** 40n })).wait();
  // Give the user some USDC but leave the deployer's own balance alone.
  return { weth: W, usdc: U, router: await router.getAddress(), quoter: await quoter.getAddress() };
}

// Copy the app to a temp folder, pointing config.js at the local chain.
function makeTestCopy(addrs, { realMoney, cap }) {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), "pocketswap-e2e-"));
  fs.cpSync(APP, dir, { recursive: true, filter: (p) => !p.includes(path.sep + "tests") });
  const cfgPath = path.join(dir, "config.js");
  let cfg = fs.readFileSync(cfgPath, "utf8");
  cfg = cfg.replace(/defaultNetwork: "[^"]+"/, 'defaultNetwork: "local"');
  cfg = cfg.replace("networks: {", `networks: {
    local: { label: "Local test chain (${realMoney ? "REAL" : "TEST"} money)", isRealMoney: ${realMoney}, chainId: 31337, rpcUrl: "${RPC}",
      explorer: "http://explorer.invalid", nativeSymbol: "ETH",
      uniswap: { quoterV2: "${addrs.quoter}", swapRouter02: "${addrs.router}" }, weth: "${addrs.weth}",
      usdc: { address: "${addrs.usdc}", symbol: "USDC", decimals: 6 }, gasReserveEth: "0.001", maxTradeUsd: ${cap}, faucets: [] },`);
  fs.writeFileSync(cfgPath, cfg);
  const idx = path.join(dir, "index.html");
  fs.writeFileSync(idx, fs.readFileSync(idx, "utf8").replace("connect-src 'self'", "connect-src 'self' " + RPC));
  return dir;
}

// Start the app's own serve.py on the temp copy.
async function startServer(dir) {
  const py = process.platform === "win32" ? "python" : "python3";
  const child = spawn(py, [path.join(dir, "serve.py")], { env: { ...process.env, PORT: String(PORT) }, stdio: "pipe" });
  for (let i = 0; i < 50; i++) {
    try { const r = await fetch(`http://127.0.0.1:${PORT}/`); if (r.ok) return child; } catch (e) { /* not up yet */ }
    await new Promise((r) => setTimeout(r, 100));
  }
  child.kill(); throw new Error("serve.py did not start");
}

// Open the page with a fake "MetaMask" that forwards to the local chain, where
// the test account is unlocked (so "confirm in MetaMask" happens automatically).
async function openPage(browser, account) {
  const page = await browser.newPage({ viewport: { width: 390, height: 844 } }); // phone-sized
  const errors = [];
  page.on("pageerror", (e) => errors.push(String(e)));
  // Content-Security-Policy blocks show up as console errors; treat them as failures.
  page.on("console", (m) => { if (m.type() === "error" && /Content Security Policy|Refused to/i.test(m.text())) errors.push(m.text()); });
  let connected = false;
  const ctl = { rejectNext: false };
  await page.exposeFunction("__rpc", async (method, params) => {
    if (method === "eth_requestAccounts") { connected = true; return [account]; }
    if (method === "eth_accounts") return connected ? [account] : [];
    if (method === "wallet_switchEthereumChain" || method === "wallet_addEthereumChain") return null;
    if (method === "eth_sendTransaction" && ctl.rejectNext) { ctl.rejectNext = false; throw Object.assign(new Error("MetaMask Tx Signature: User denied transaction signature."), { code: 4001 }); }
    const r = await fetch(RPC, { method: "POST", headers: { "content-type": "application/json" }, body: JSON.stringify({ jsonrpc: "2.0", id: 1, method, params: params || [] }) });
    const j = await r.json();
    if (j.error) throw Object.assign(new Error(j.error.message), { code: j.error.code, data: j.error.data });
    return j.result;
  });
  await page.addInitScript(() => {
    window.ethereum = {
      isMetaMask: true,
      request: async ({ method, params }) => {
        try { return await window.__rpc(method, params); }
        catch (e) { const err = new Error(e.message); err.code = e.code; err.data = e.data; throw err; }
      },
      on() {}, removeListener() {},
    };
  });
  await page.goto(`http://127.0.0.1:${PORT}/`);
  return { page, errors, ctl };
}

// Wait until the page's status message matches `re`, or fail with what it says.
async function waitMsg(page, re, ms = 30000) {
  const end = Date.now() + ms;
  let last = "";
  while (Date.now() < end) {
    last = await page.textContent("#msg");
    if (re.test(last)) return last;
    await page.waitForTimeout(200);
  }
  throw new Error("Timed out waiting for " + re + ", message was: " + last);
}

// Type an amount and wait for the quote box to fill in.
async function quote(page, amount) {
  await page.fill("#amountIn", amount);
  await page.waitForFunction(() => /\d/.test(document.querySelector("#outText").textContent), null, { timeout: 15000 });
}

// Run all the checks.
async function main() {
  const provider = new ethers.JsonRpcProvider(RPC);
  const deployer = await provider.getSigner(0);
  const user = await provider.getSigner(1);
  const USER = await user.getAddress();
  const addrs = await deployUniswap(deployer);
  const usdcC = new ethers.Contract(addrs.usdc, ["function mint(address,uint256)", "function balanceOf(address) view returns (uint256)", "function allowance(address,address) view returns (uint256)"], deployer);
  await (await usdcC.mint(USER, 5000n * 10n ** 6n)).wait();
  const wethC = new ethers.Contract(addrs.weth, ["function balanceOf(address) view returns (uint256)"], provider);
  console.log("deployed", addrs);

  const browser = await chromium.launch();
  let server;
  try {
    // ---------- 1. Test-money network: connect, sell, buy
    let dir = makeTestCopy(addrs, { realMoney: false, cap: null });
    server = await startServer(dir);
    let { page, errors, ctl } = await openPage(browser, USER);
    await page.waitForSelector("#contractCheck.good", { timeout: 15000 });
    assert.match(await page.textContent("#actionBtn"), /Connect MetaMask/);
    await page.click("#actionBtn");
    await page.waitForFunction(() => document.querySelector("#walletText").textContent.includes("…"));
    console.log("ok  connect");

    // Pressing "reject" in MetaMask sends nothing and says so plainly.
    await page.click("#sideSell");
    await quote(page, "0.1");
    const before = await provider.getBalance(USER);
    ctl.rejectNext = true;
    await page.click("#actionBtn");
    await waitMsg(page, /cancelled it in MetaMask/);
    assert.equal(await provider.getBalance(USER), before);
    console.log("ok  rejecting in MetaMask sends nothing");

    // Sell 0.5 ETH
    const eth0 = await provider.getBalance(USER), usdc0 = await usdcC.balanceOf(USER);
    await page.click("#sideSell");
    await quote(page, "0.5");
    const minText = await page.textContent("#minText");
    if (process.env.E2E_SHOT) await page.screenshot({ path: process.env.E2E_SHOT, fullPage: true });
    assert.match(await page.textContent("#feeText"), /0\.05%/);
    await page.click("#actionBtn");
    await waitMsg(page, /Trade done/);
    const eth1 = await provider.getBalance(USER), usdc1 = await usdcC.balanceOf(USER);
    const gotUsdc = usdc1 - usdc0;
    const minUsdc = ethers.parseUnits(minText.replace(/[^\d.]/g, ""), 6);
    assert.ok(gotUsdc >= minUsdc, `got ${gotUsdc} < min ${minUsdc}`);
    assert.ok(gotUsdc > 1400n * 10n ** 6n && gotUsdc < 1500n * 10n ** 6n, "about 1,49x USDC for 0.5 ETH at 3000: " + gotUsdc);
    assert.ok(eth0 - eth1 >= ethers.parseEther("0.5") && eth0 - eth1 < ethers.parseEther("0.51"));
    console.log("ok  sell 0.5 ETH ->", ethers.formatUnits(gotUsdc, 6), "USDC (min was", minText + ")");

    // Buy ETH with 1000 USDC (needs approve first)
    await page.click("#sideBuy");
    await quote(page, "1000");
    await page.click("#actionBtn");
    await waitMsg(page, /Trade done/, 45000);
    const eth2 = await provider.getBalance(USER), usdc2 = await usdcC.balanceOf(USER);
    assert.equal(usdc1 - usdc2, 1000n * 10n ** 6n);
    assert.ok(eth2 - eth1 > ethers.parseEther("0.32") && eth2 - eth1 < ethers.parseEther("0.34"), "about 0.33 ETH: " + (eth2 - eth1));
    assert.equal(await wethC.balanceOf(addrs.router), 0n, "no WETH may be left stuck in the router");
    assert.equal(await wethC.balanceOf(USER), 0n, "user gets plain ETH, not WETH");
    assert.equal(await usdcC.allowance(USER, addrs.router), 0n, "exact approval used up, nothing unlimited left");
    console.log("ok  buy with 1000 USDC ->", ethers.formatEther(eth2 - eth1), "ETH; exact approval used up; no WETH left");
    const hist = await page.textContent("#history");
    assert.match(hist, /BUY .*done/); assert.match(hist, /SELL .*done/);
    console.log("ok  history shows both trades");

    // A trade left "pending" (page closed before it was mined) is settled on reload.
    await page.evaluate(() => {
      for (const k of Object.keys(localStorage)) {
        if (!k.startsWith("pocketswap:history:")) continue;
        const list = JSON.parse(localStorage.getItem(k));
        list.forEach((e) => { e.status = "pending"; });
        localStorage.setItem(k, JSON.stringify(list));
      }
    });
    await page.reload();
    await page.waitForSelector("#contractCheck.good", { timeout: 15000 });
    await page.waitForFunction(() => !/pending/.test(document.querySelector("#history").textContent) && /done/.test(document.querySelector("#history").textContent), null, { timeout: 15000 });
    console.log("ok  pending trades are settled from the chain on reload");

    // Paying more USDC than you have is blocked before MetaMask.
    await page.click("#sideBuy");
    await quote(page, "6000");
    assert.equal(await page.isDisabled("#actionBtn"), true);
    assert.match(await page.textContent("#msg"), /do not have that much USDC/);
    console.log("ok  over-balance trade blocked");
    // A trade that would move the pool price a lot is blocked too.
    await quote(page, "100000");
    assert.equal(await page.isDisabled("#actionBtn"), true);
    assert.match(await page.textContent("#msg"), /Price impact is too high/);
    console.log("ok  high price impact blocked");

    // Bad input shows a plain message
    await page.fill("#amountIn", "1.2.3");
    await waitMsg(page, /digits and one dot/);
    console.log("ok  bad input message");
    assert.deepEqual(errors, [], "no page errors");
    await page.close(); server.kill();

    // ---------- 2. Real-money guards (cap $200, checkbox)
    dir = makeTestCopy(addrs, { realMoney: true, cap: 200 });
    server = await startServer(dir);
    ({ page, errors } = await openPage(browser, USER));
    await page.waitForSelector("#contractCheck.good", { timeout: 15000 });
    assert.equal(await page.isVisible("#realBanner"), true);
    await page.click("#actionBtn"); // connect
    await page.waitForFunction(() => document.querySelector("#walletText").textContent.includes("…"));
    await page.click("#sideSell");
    await quote(page, "0.2"); // ~ $600 > $200 cap
    assert.equal(await page.isDisabled("#actionBtn"), true);
    assert.match(await page.textContent("#msg"), /cap/);
    await quote(page, "0.01"); // ~ $30
    assert.equal(await page.isDisabled("#actionBtn"), true);
    assert.match(await page.textContent("#msg"), /real-money box/);
    await page.check("#realConfirm");
    assert.equal(await page.isDisabled("#actionBtn"), false);
    console.log("ok  real-money: cap and checkbox both enforced");
    assert.deepEqual(errors, [], "no page errors");
    await page.close(); server.kill(); server = null;

    // ---------- 3. On-chain slippage protection: ask for more than the pool can give
    const S = require(path.join(APP, "swap.js"));
    const net = { weth: addrs.weth, usdc: { address: addrs.usdc, decimals: 6 }, uniswap: { swapRouter02: addrs.router } };
    const tx = S.buildSwapTx({ side: "sell", net, amountIn: ethers.parseEther("0.1"), minOut: 400n * 10n ** 6n, fee: 500, user: USER, deadline: Math.floor(Date.now() / 1000) + 600 });
    await assert.rejects(provider.call({ ...tx, from: USER }), /Too little received/);
    const old = S.buildSwapTx({ side: "sell", net, amountIn: ethers.parseEther("0.1"), minOut: 1n, fee: 500, user: USER, deadline: 1 });
    await assert.rejects(provider.call({ ...old, from: USER }), /Transaction too old/);
    console.log("ok  chain refuses too-little-received and expired trades");

    console.log("\nALL E2E CHECKS PASSED");
  } finally {
    if (server) server.kill();
    await browser.close();
  }
}

main().catch((e) => { console.error(e); process.exit(1); });

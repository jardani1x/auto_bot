// swap.js - the "maths and message building" part of the app.
//
// Nothing in this file talks to MetaMask or the internet. It only turns
// numbers into other numbers, and trade details into the exact bytes that
// get sent to the Uniswap router. Keeping it separate means it can be tested
// on its own (see tests/unit.test.mjs).
//
// Words used below:
//   * "wei" / "base units": coins are stored as whole numbers. 1 ETH is
//     1_000_000_000_000_000_000 wei (18 decimals). 1 USDC is 1_000_000 units
//     (6 decimals). We use JavaScript BigInt (numbers ending in "n") so no
//     precision is ever lost.
//   * "bps" (basis points): 1 bps = 0.01%. 50 bps = 0.5%.

(function (root) {
  "use strict";

  // The Uniswap SwapRouter02 understands this special address as "keep the
  // coins inside the router for the next step" (used when we turn WETH back
  // into ETH). Source: Uniswap swap-router-contracts, libraries/Constants.sol.
  const ROUTER_KEEPS_IT = "0x0000000000000000000000000000000000000002";

  // Human-readable descriptions of the contract functions we call.
  const ROUTER_ABI = [
    "function multicall(uint256 deadline, bytes[] data) payable returns (bytes[] results)",
    "function exactInputSingle((address tokenIn, address tokenOut, uint24 fee, address recipient, uint256 amountIn, uint256 amountOutMinimum, uint160 sqrtPriceLimitX96) params) payable returns (uint256 amountOut)",
    "function unwrapWETH9(uint256 amountMinimum, address recipient) payable",
  ];
  const QUOTER_ABI = [
    "function quoteExactInputSingle((address tokenIn, address tokenOut, uint256 amountIn, uint24 fee, uint160 sqrtPriceLimitX96) params) returns (uint256 amountOut, uint160 sqrtPriceX96After, uint32 initializedTicksCrossed, uint256 gasEstimate)",
  ];
  const ERC20_ABI = [
    "function balanceOf(address owner) view returns (uint256)",
    "function allowance(address owner, address spender) view returns (uint256)",
    "function approve(address spender, uint256 amount) returns (bool)",
    "function decimals() view returns (uint8)",
    "function symbol() view returns (string)",
  ];

  // Get the ethers library, whether we run in a browser or in Node tests.
  function getEthers() {
    const e = root.ethers;
    if (!e) throw new Error("The ethers library did not load.");
    return e;
  }

  // Turn what the person typed (e.g. "0.05") into base units (a BigInt).
  // Throws an Error with a friendly message if the text is not a valid amount.
  function parseAmount(text, decimals) {
    let cleaned = String(text == null ? "" : text).trim();
    if (cleaned === "") throw new Error("Type an amount first.");
    // Some phone keyboards type a comma for the decimal point. We accept one
    // comma as a decimal point, but refuse "1,000"-style text, because it could
    // mean one thousand OR one, and guessing wrong with money is not okay.
    if (cleaned.includes(",")) {
      if (cleaned.includes(".") || /,\d{3}$/.test(cleaned) || (cleaned.match(/,/g) || []).length > 1) {
        throw new Error("Unclear amount. Do not use thousands separators: type 1000 or 0.5");
      }
      cleaned = cleaned.replace(",", ".");
    }
    if (!/^\d*\.?\d*$/.test(cleaned) || cleaned === ".") {
      throw new Error("Use only digits and one dot, like 0.05");
    }
    const parts = cleaned.split(".");
    if (parts[1] && parts[1].length > decimals) {
      throw new Error("Too many decimal places (this coin allows " + decimals + ").");
    }
    const value = getEthers().parseUnits(cleaned.startsWith(".") ? "0" + cleaned : cleaned, decimals);
    if (value <= 0n) throw new Error("The amount must be more than zero.");
    return value;
  }

  // Turn base units back into readable text, cut to `maxDecimals` digits
  // after the dot (rounded down, so we never show more than you have).
  function formatAmount(value, decimals, maxDecimals) {
    const full = getEthers().formatUnits(value, decimals);
    const keep = maxDecimals == null ? 6 : maxDecimals;
    let [whole, frac = ""] = full.split(".");
    frac = frac.slice(0, keep).replace(/0+$/, "");
    whole = whole.replace(/\B(?=(\d{3})+(?!\d))/g, ",");
    return frac ? whole + "." + frac : whole;
  }

  // The least you accept to receive: the quote minus the slippage allowance.
  // Example: quote 1000, slippage 50 bps (0.5%) -> 995.
  function applySlippage(quotedOut, slippageBps) {
    if (slippageBps < 0 || slippageBps > 5000) throw new Error("Slippage must be between 0% and 50%.");
    return (quotedOut * BigInt(10000 - slippageBps)) / 10000n;
  }

  // How much worse your trade's price is than a tiny "test" trade's price,
  // in bps. The tiny trade shows the pool's price before you move it.
  // Prices are compared as out/in, cross-multiplied so we stay in whole numbers.
  function priceImpactBps(smallIn, smallOut, bigIn, bigOut) {
    if (smallIn <= 0n || smallOut <= 0n || bigIn <= 0n) return null;
    // ratio = (bigOut/bigIn) / (smallOut/smallIn) = bigOut*smallIn / (bigIn*smallOut)
    const ratioBps = (bigOut * smallIn * 10000n) / (bigIn * smallOut);
    const impact = 10000n - ratioBps;
    return Number(impact < 0n ? 0n : impact);
  }

  // A trade direction in plain words: "sell" = ETH -> USDC, "buy" = USDC -> ETH.
  // Returns which token goes in and which comes out.
  function tokensFor(side, net) {
    if (side === "sell") {
      return { tokenIn: net.weth, tokenOut: net.usdc.address, inIsEth: true, outIsEth: false };
    }
    if (side === "buy") {
      return { tokenIn: net.usdc.address, tokenOut: net.weth, inIsEth: false, outIsEth: true };
    }
    throw new Error("Side must be 'buy' or 'sell'.");
  }

  // Build the exact transaction for the Uniswap router.
  //   side       "buy" (USDC -> ETH) or "sell" (ETH -> USDC)
  //   net        the network entry from config.js
  //   amountIn   how much goes in, in base units
  //   minOut     the least we accept back, in base units (after slippage)
  //   fee        the Uniswap pool fee tier (e.g. 500)
  //   user       your wallet address (where the coins are sent)
  //   deadline   unix time (seconds) after which the trade cancels itself
  // Returns { to, data, value } ready for MetaMask.
  function buildSwapTx({ side, net, amountIn, minOut, fee, user, deadline }) {
    const ethers = getEthers();
    if (!ethers.isAddress(user)) throw new Error("Wallet address looks wrong.");
    if (amountIn <= 0n) throw new Error("Amount must be more than zero.");
    if (minOut <= 0n) throw new Error("Minimum received must be more than zero.");
    const router = new ethers.Interface(ROUTER_ABI);
    const t = tokensFor(side, net);
    const steps = [];

    if (t.outIsEth) {
      // Buying ETH: swap USDC -> WETH, keep the WETH in the router, then
      // "unwrap" it into normal ETH and send that to you. Both steps happen in
      // one transaction, so it either fully works or fully cancels.
      steps.push(router.encodeFunctionData("exactInputSingle", [{
        tokenIn: t.tokenIn, tokenOut: t.tokenOut, fee, recipient: ROUTER_KEEPS_IT,
        amountIn, amountOutMinimum: minOut, sqrtPriceLimitX96: 0n,
      }]));
      steps.push(router.encodeFunctionData("unwrapWETH9", [minOut, user]));
    } else {
      // Selling ETH: send ETH with the transaction; the router wraps it into
      // WETH by itself and pays the USDC straight to you.
      steps.push(router.encodeFunctionData("exactInputSingle", [{
        tokenIn: t.tokenIn, tokenOut: t.tokenOut, fee, recipient: user,
        amountIn, amountOutMinimum: minOut, sqrtPriceLimitX96: 0n,
      }]));
    }

    return {
      to: net.uniswap.swapRouter02,
      data: router.encodeFunctionData("multicall", [BigInt(deadline), steps]),
      value: t.inIsEth ? amountIn : 0n,
    };
  }

  // Build a MetaMask link that opens this page inside the MetaMask phone app.
  // Example: https://example.com/app/ -> https://metamask.app.link/dapp/example.com/app/
  function metamaskDeepLink(pageUrl) {
    const u = new URL(pageUrl);
    return "https://metamask.app.link/dapp/" + u.host + u.pathname + u.search;
  }

  // Turn a price feed's raw candle data into the shape the chart wants:
  // [{ time, open, high, low, close }] sorted oldest first.
  //   source "coinbase": rows are [time, low, high, open, close, volume], newest first
  //   source "okx":      rows are [ms, open, high, low, close, ...], newest first
  function parseCandles(source, raw) {
    let rows;
    if (source === "coinbase") {
      if (!Array.isArray(raw)) throw new Error("Unexpected Coinbase reply.");
      rows = raw.map((r) => ({ time: Number(r[0]), low: +r[1], high: +r[2], open: +r[3], close: +r[4] }));
    } else if (source === "okx") {
      if (!raw || raw.code !== "0" || !Array.isArray(raw.data)) throw new Error("Unexpected OKX reply.");
      rows = raw.data.map((r) => ({ time: Math.floor(Number(r[0]) / 1000), open: +r[1], high: +r[2], low: +r[3], close: +r[4] }));
    } else {
      throw new Error("Unknown price source: " + source);
    }
    const ok = rows.filter((c) => Number.isFinite(c.time) && [c.open, c.high, c.low, c.close].every((x) => Number.isFinite(x) && x > 0));
    ok.sort((a, b) => a.time - b.time);
    // Remove duplicate times (the chart refuses them).
    return ok.filter((c, i) => i === 0 || c.time !== ok[i - 1].time);
  }

  const api = {
    ROUTER_KEEPS_IT, ROUTER_ABI, QUOTER_ABI, ERC20_ABI,
    parseAmount, formatAmount, applySlippage, priceImpactBps, tokensFor,
    buildSwapTx, metamaskDeepLink, parseCandles,
  };
  root.AutobotSwap = api;
  if (typeof module !== "undefined" && module.exports) module.exports = api;
})(typeof globalThis !== "undefined" ? globalThis : window);

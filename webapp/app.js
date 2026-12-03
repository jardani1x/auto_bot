// app.js - everything you see and click on the page.
//
// How a trade works, step by step:
//   1. You pick Buy or Sell and type an amount.
//   2. The app asks Uniswap's "quoter" contract how much you would get back,
//      in every pool fee tier, and keeps the best one. (Reading is free.)
//   3. You press the button. If you are buying ETH with USDC, MetaMask first
//      asks you to let the Uniswap router spend exactly that much USDC.
//   4. The app asks for a fresh quote, works out the minimum you accept
//      (quote minus slippage), and hands the transaction to MetaMask.
//   5. You check it in MetaMask and confirm. The app waits for it to be mined
//      and shows the result with a link to the block explorer.
//
// Private keys never touch this page. Only MetaMask can sign.

(function () {
  "use strict";

  const CFG = window.AUTOBOT_CONFIG;
  const S = window.AutobotSwap;
  const ethers = window.ethers;

  // Everything the page currently knows, in one place.
  const state = {
    netKey: null, net: null, readProvider: null,
    wallet: null, account: null, walletChainId: null,
    side: "buy", slippageBps: CFG.defaultSlippageBps, timeframe: "1h",
    contractsOk: false, quote: null, quoteSeq: 0, busy: false,
    balances: null, ethUsd: null, chart: null, candles: null, poolLine: null,
  };

  // Short helper: find an element by its id.
  function $(id) { return document.getElementById(id); }

  // Read a saved setting from this browser, or a default if there is none
  // (some private-browsing modes block storage, so we never let it crash).
  function loadSetting(key, fallback) {
    try { const v = localStorage.getItem("pocketswap:" + key); return v == null ? fallback : JSON.parse(v); }
    catch (e) { return fallback; }
  }

  // Save a setting in this browser. Failing to save is harmless.
  function saveSetting(key, value) {
    try { localStorage.setItem("pocketswap:" + key, JSON.stringify(value)); } catch (e) { /* ignore */ }
  }

  // Show a message under the trade button. kind: "ok", "err", "warn" or "".
  function say(text, kind) {
    const el = $("msg");
    el.textContent = text || "";
    el.className = "msg small " + (kind || "");
  }

  // Put a link inside the message area (used for "view on explorer").
  function sayLink(prefix, href, linkText, kind) {
    const el = $("msg");
    el.textContent = prefix + " ";
    const a = document.createElement("a");
    a.href = href; a.target = "_blank"; a.rel = "noopener noreferrer"; a.textContent = linkText;
    el.appendChild(a);
    el.className = "msg small " + (kind || "");
  }

  // Turn any wallet / network error into one short sentence a person can act on.
  function friendlyError(err) {
    const code = err && (err.code || (err.info && err.info.error && err.info.error.code));
    const text = String((err && (err.shortMessage || err.reason || err.message)) || err);
    if (code === 4001 || code === "ACTION_REJECTED" || /user (rejected|denied)/i.test(text)) return "You cancelled it in MetaMask. Nothing was sent.";
    if (/Too little received/i.test(text)) return "Price moved more than your slippage limit, so the trade was cancelled. Nothing was swapped.";
    // STF = "safe transfer from failed": the router could not take your coins.
    if (/\bSTF\b/.test(text)) return "The router could not take your USDC (balance or approval too low). Nothing was swapped.";
    if (/Transaction too old/i.test(text)) return "The trade took too long and expired. Nothing was swapped.";
    if (/insufficient funds/i.test(text)) return "Not enough ETH to pay for the trade plus the network fee.";
    if (code === -32002) return "MetaMask is already showing a request. Open MetaMask and answer it.";
    if (/failed to fetch|NetworkError|timeout|ECONN|could not detect network|SERVER_ERROR/i.test(text)) return "Could not reach the network. Check your connection and try again.";
    return text.length > 180 ? text.slice(0, 180) + "…" : text;
  }

  // ---------------------------------------------------------------- wallet

  // Find MetaMask. Modern wallets announce themselves (EIP-6963); we prefer
  // the one that says it is MetaMask, and fall back to window.ethereum.
  function discoverWallet() {
    return new Promise((resolve) => {
      const found = [];
      function onAnnounce(ev) { if (ev && ev.detail && ev.detail.provider) found.push(ev.detail); }
      window.addEventListener("eip6963:announceProvider", onAnnounce);
      window.dispatchEvent(new Event("eip6963:requestProvider"));
      setTimeout(() => {
        window.removeEventListener("eip6963:announceProvider", onAnnounce);
        const mm = found.find((d) => d.info && d.info.rdns === "io.metamask");
        resolve((mm && mm.provider) || (found[0] && found[0].provider) || window.ethereum || null);
      }, 300);
    });
  }

  // Ask MetaMask to connect and remember which account it gave us.
  async function connectWallet() {
    if (!state.wallet) { showNoWallet(); return; }
    const accounts = await state.wallet.request({ method: "eth_requestAccounts" });
    setAccount(accounts && accounts[0]);
    state.walletChainId = parseInt(await state.wallet.request({ method: "eth_chainId" }), 16);
    render();
    await refreshBalances();
  }

  // Store the active account (or none) and update the header button.
  function setAccount(addr) {
    state.account = addr ? ethers.getAddress(addr) : null;
    state.balances = null; // never show or use another account's balances
    $("walletText").textContent = state.account ? state.account.slice(0, 6) + "…" + state.account.slice(-4) : "not connected";
    $("connectBtn").textContent = state.account ? "Connected" : "Connect";
    renderHistory();
  }

  // Make sure MetaMask is on the network chosen in the app; add it if missing.
  async function ensureWalletChain() {
    const net = state.net;
    const hex = "0x" + net.chainId.toString(16);
    if (state.walletChainId === net.chainId) return;
    try {
      await state.wallet.request({ method: "wallet_switchEthereumChain", params: [{ chainId: hex }] });
    } catch (err) {
      const code = err && (err.code || (err.data && err.data.originalError && err.data.originalError.code));
      if (code !== 4902) throw err;
      // 4902 = MetaMask does not know this network yet, so we offer to add it.
      await state.wallet.request({
        method: "wallet_addEthereumChain",
        params: [{
          chainId: hex, chainName: net.label.replace(/\s*\(.*\)$/, ""),
          nativeCurrency: { name: "Ether", symbol: "ETH", decimals: 18 },
          rpcUrls: [net.rpcUrl], blockExplorerUrls: [net.explorer],
        }],
      });
    }
    state.walletChainId = parseInt(await state.wallet.request({ method: "eth_chainId" }), 16);
    if (state.walletChainId !== net.chainId) throw new Error("MetaMask is still on another network.");
  }

  // A fresh "signer" (the thing that asks MetaMask to sign) for each action,
  // so a network switch in MetaMask can never leave us with a stale one.
  async function getSigner() {
    const bp = new ethers.BrowserProvider(state.wallet, "any");
    return bp.getSigner(state.account);
  }

  // ---------------------------------------------------------------- network

  // Switch the whole app to another network from config.js.
  async function selectNetwork(key) {
    if (!CFG.networks[key]) key = CFG.defaultNetwork;
    state.netKey = key;
    state.net = CFG.networks[key];
    state.readProvider = new ethers.JsonRpcProvider(state.net.rpcUrl, state.net.chainId, { staticNetwork: true });
    state.contractsOk = false; state.quote = null; state.balances = null;
    $("realConfirm").checked = false;
    saveSetting("network", key);
    renderBanners();
    renderHistory();
    render();
    await checkContracts();
    await refreshBalances();
    requoteSoon(0);
  }

  // Read each contract on the chain and make sure it is what config.js says.
  // This catches a typo'd or wrong address before any money moves.
  async function checkContracts() {
    const net = state.net, p = state.readProvider, el = $("contractCheck");
    el.textContent = "Checking contracts…"; el.className = "small muted";
    try {
      const addrs = [net.uniswap.quoterV2, net.uniswap.swapRouter02, net.weth, net.usdc.address];
      const codes = await Promise.all(addrs.map((a) => p.getCode(a)));
      codes.forEach((c, i) => { if (!c || c === "0x") throw new Error("No contract at " + addrs[i]); });
      const usdc = new ethers.Contract(net.usdc.address, S.ERC20_ABI, p);
      const weth = new ethers.Contract(net.weth, S.ERC20_ABI, p);
      const [uSym, uDec, wSym, wDec] = await Promise.all([usdc.symbol(), usdc.decimals(), weth.symbol(), weth.decimals()]);
      if (uSym !== net.usdc.symbol || Number(uDec) !== net.usdc.decimals) throw new Error("USDC contract says " + uSym + "/" + uDec);
      if (wSym !== "WETH" || Number(wDec) !== 18) throw new Error("WETH contract says " + wSym + "/" + wDec);
      if (state.net !== net) return; // the person switched network meanwhile
      state.contractsOk = true;
      el.textContent = "Contracts checked ✓"; el.className = "small good";
    } catch (err) {
      if (state.net !== net) return;
      state.contractsOk = false;
      el.textContent = "Contract check failed, trading is off: " + friendlyError(err); el.className = "small bad";
    }
    render();
  }

  // Read your ETH and USDC balances (free, no signing).
  async function refreshBalances() {
    const net = state.net;
    if (!state.account) { $("balText").textContent = "-"; return; }
    settlePendingHistory();
    try {
      const usdc = new ethers.Contract(net.usdc.address, S.ERC20_ABI, state.readProvider);
      const [eth, usd] = await Promise.all([state.readProvider.getBalance(state.account), usdc.balanceOf(state.account)]);
      if (state.net !== net) return;
      state.balances = { eth, usdc: usd };
      $("balText").textContent = S.formatAmount(eth, 18, 5) + " ETH · " + S.formatAmount(usd, net.usdc.decimals, 2) + " USDC";
    } catch (err) {
      $("balText").textContent = "could not load";
    }
    render();
  }

  // ---------------------------------------------------------------- quotes

  let quoteTimer = null;
  // Wait a moment after typing stops, then fetch a quote (avoids one request per key press).
  function requoteSoon(delayMs) {
    clearTimeout(quoteTimer);
    quoteTimer = setTimeout(() => { requote().catch(() => {}); }, delayMs == null ? 400 : delayMs);
  }

  // Ask the quoter in every fee tier and return the best answer, or null if
  // no pool has enough coins for this trade.
  async function bestQuote(tokenIn, tokenOut, amountIn) {
    const quoter = new ethers.Contract(state.net.uniswap.quoterV2, S.QUOTER_ABI, state.readProvider);
    const tries = CFG.feeTiers.map((fee) =>
      quoter.quoteExactInputSingle.staticCall({ tokenIn, tokenOut, amountIn, fee, sqrtPriceLimitX96: 0n })
        .then((r) => ({ fee, amountOut: r[0], gasEstimate: r[3] }))
        .catch(() => null));
    const results = (await Promise.all(tries)).filter((r) => r && r.amountOut > 0n);
    results.sort((a, b) => (b.amountOut > a.amountOut ? 1 : b.amountOut < a.amountOut ? -1 : 0));
    return results[0] || null;
  }

  // Work out everything shown in the quote box for the amount typed in.
  async function computeQuote() {
    const net = state.net;
    const t = S.tokensFor(state.side, net);
    const decIn = t.inIsEth ? 18 : net.usdc.decimals;
    const decOut = t.outIsEth ? 18 : net.usdc.decimals;
    const amountIn = S.parseAmount($("amountIn").value, decIn);
    const best = await bestQuote(t.tokenIn, t.tokenOut, amountIn);
    if (!best) throw new Error("No Uniswap pool on this network can fill that trade right now.");
    // A tiny trade in the same pool shows the price before your trade moves it.
    let small = amountIn / 1000n; if (small === 0n) small = 1n;
    const quoter = new ethers.Contract(net.uniswap.quoterV2, S.QUOTER_ABI, state.readProvider);
    let impact = null, smallOut = null;
    try {
      const r = await quoter.quoteExactInputSingle.staticCall({ tokenIn: t.tokenIn, tokenOut: t.tokenOut, amountIn: small, fee: best.fee, sqrtPriceLimitX96: 0n });
      smallOut = r[0];
      impact = S.priceImpactBps(small, smallOut, amountIn, best.amountOut);
    } catch (e) { impact = null; }
    const minOut = S.applySlippage(best.amountOut, state.slippageBps);
    // Pool price of 1 ETH in USDC, taken from the tiny quote so it shows the
    // pool's price before your own trade moves it (pool fee included).
    let poolPrice = null;
    if (smallOut && smallOut > 0n) {
      const ethPart = Number(ethers.formatUnits(t.inIsEth ? small : smallOut, 18));
      const usdPart = Number(ethers.formatUnits(t.inIsEth ? smallOut : small, net.usdc.decimals));
      poolPrice = ethPart > 0 ? usdPart / ethPart : null;
    }
    // USD size of the trade, for the real-money cap (USDC counted as $1).
    // For a sell we value the ETH you put in at the pool price BEFORE your
    // trade, and also look at what comes out, and use the bigger of the two,
    // so a high-impact trade cannot slip under the cap.
    let usdSize;
    if (t.inIsEth) {
      const outUsd = Number(ethers.formatUnits(best.amountOut, net.usdc.decimals));
      const inUsd = poolPrice ? Number(ethers.formatEther(amountIn)) * poolPrice : Infinity;
      usdSize = Math.max(outUsd, inUsd);
    } else {
      usdSize = Number(ethers.formatUnits(amountIn, net.usdc.decimals));
    }
    return { side: state.side, net, amountIn, decIn, decOut, fee: best.fee, amountOut: best.amountOut, minOut, impact, usdSize, poolPrice, t };
  }

  // Refresh the quote box. A number tags each request so an old, slow answer
  // can never overwrite a newer one.
  async function requote() {
    const seq = ++state.quoteSeq;
    if (!$("amountIn").value.trim()) { state.quote = null; render(); say(""); return; }
    $("outText").textContent = "…";
    try {
      const q = await computeQuote();
      if (seq !== state.quoteSeq) return;
      state.quote = q; say("");
      estimateGasFee(q, seq);
    } catch (err) {
      if (seq !== state.quoteSeq) return;
      state.quote = null;
      say(friendlyError(err), "err");
    }
    render();
  }

  // Estimate the network fee in ETH. Only possible when MetaMask is connected
  // on the right network (and, for buys, after USDC is approved).
  async function estimateGasFee(q, seq) {
    $("gasText").textContent = "-";
    if (!state.account) return;
    try {
      const tx = S.buildSwapTx({ side: q.side, net: q.net, amountIn: q.amountIn, minOut: q.minOut, fee: q.fee, user: state.account, deadline: nowSec() + 600 });
      const [gas, feeData] = await Promise.all([
        state.readProvider.estimateGas({ ...tx, from: state.account }),
        state.readProvider.getFeeData(),
      ]);
      const price = feeData.maxFeePerGas || feeData.gasPrice || 0n;
      if (seq !== state.quoteSeq) return;
      const feeEth = Number(ethers.formatEther(gas * price));
      const usd = state.ethUsd ? " (~$" + (feeEth * state.ethUsd).toFixed(feeEth * state.ethUsd < 0.1 ? 4 : 2) + ")" : "";
      $("gasText").textContent = feeEth.toPrecision(2) + " ETH" + usd;
    } catch (e) {
      if (seq === state.quoteSeq) $("gasText").textContent = q.side === "buy" ? "after USDC approval" : "-";
    }
  }

  // Current time in whole seconds (what blockchains use).
  function nowSec() { return Math.floor(Date.now() / 1000); }

  // ---------------------------------------------------------------- trading

  // Everything that must be true before a trade is allowed. Returns a reason
  // string if something blocks the trade, or "" if all is fine.
  function blockReason(q) {
    const net = state.net;
    if (!state.contractsOk) return "Contract check has not passed.";
    if (!q) return "Get a quote first.";
    if (q.impact == null && net.isRealMoney) return "Could not measure price impact, so the trade is blocked to be safe. Try again.";
    if (q.impact != null && q.impact > CFG.priceImpactBlockBps) return "Price impact is too high (" + (q.impact / 100).toFixed(1) + "%). Try a smaller amount.";
    if (net.isRealMoney && net.maxTradeUsd != null && q.usdSize > net.maxTradeUsd) return "Over the $" + net.maxTradeUsd + " single-trade cap set in config.js.";
    if (net.isRealMoney && !$("realConfirm").checked) return "Tick the real-money box first.";
    if (state.balances) {
      if (q.t.inIsEth) {
        const reserve = ethers.parseEther(net.gasReserveEth);
        if (q.amountIn > state.balances.eth) return "You do not have that much ETH.";
        if (q.amountIn + reserve > state.balances.eth) return "Leave about " + net.gasReserveEth + " ETH for the network fee (use Max).";
      } else if (q.amountIn > state.balances.usdc) {
        return "You do not have that much USDC.";
      }
    }
    return "";
  }

  // The big button: connect, switch network, approve, or trade, whatever comes next.
  async function onAction() {
    if (state.busy) return;
    state.busy = true; render();
    try {
      if (!state.account) { await connectWallet(); return; }
      await ensureWalletChain();
      await doTrade();
    } catch (err) {
      say(friendlyError(err), "err");
    } finally {
      state.busy = false; render();
    }
  }

  // Run one trade from start to finish (approve if needed, then swap).
  async function doTrade() {
    const net = state.net, account = state.account;
    // If the network or account changes mid-trade, stop: every number below
    // belongs to the network and account the trade started on.
    const assertUnchanged = () => {
      if (state.net !== net || state.account !== account) throw new Error("The network or account changed during the trade. Nothing more was sent; check and press the button again.");
    };
    say("Getting a fresh quote…");
    // Always re-quote right before sending, so the minimum is based on now.
    const q = await computeQuote();
    state.quote = q; render();
    const reason = blockReason(q);
    if (reason) { say(reason, "err"); return; }
    const signer = await getSigner();

    if (!q.t.inIsEth) {
      // Buying ETH with USDC: the router may only take USDC you allow it to.
      // We allow exactly this trade's amount, never an unlimited amount.
      const usdc = new ethers.Contract(net.usdc.address, S.ERC20_ABI, signer);
      const allowed = await usdc.allowance(state.account, net.uniswap.swapRouter02);
      if (allowed < q.amountIn) {
        say("Step 1 of 2: approve " + S.formatAmount(q.amountIn, q.decIn, 6) + " USDC in MetaMask…", "warn");
        const atx = await usdc.approve(net.uniswap.swapRouter02, q.amountIn);
        say("Waiting for the approval to be mined…", "warn");
        const ar = await atx.wait();
        if (!ar || ar.status !== 1) throw new Error("The approval failed on the chain.");
        // The approval took time; the price may have moved. Quote again and
        // re-check every rule before asking for the swap itself.
        say("Approved ✓ Getting a fresh quote…", "warn");
        assertUnchanged();
        const again = await computeQuote();
        assertUnchanged();
        if (again.net !== net || again.amountIn !== q.amountIn || again.side !== q.side) throw new Error("The amount changed during approval. Press the button again.");
        Object.assign(q, again);
        state.quote = q; render();
        const reason2 = blockReason(q);
        if (reason2) { say(reason2, "err"); return; }
      }
    }

    assertUnchanged();
    if (q.net !== net) throw new Error("The network changed. Press the button again.");
    const deadline = nowSec() + CFG.deadlineMinutes * 60;
    const tx = S.buildSwapTx({
      side: q.side, net, amountIn: q.amountIn, minOut: q.minOut, fee: q.fee,
      user: account, deadline,
    });
    say((q.t.inIsEth ? "" : "Step 2 of 2: ") + "Confirm the swap in MetaMask…", "warn");
    const sent = await signer.sendTransaction(tx);
    const entry = {
      time: Date.now(), chainId: net.chainId, hash: sent.hash, side: q.side,
      pay: S.formatAmount(q.amountIn, q.decIn, 6) + (q.t.inIsEth ? " ETH" : " USDC"),
      get: "≥ " + S.formatAmount(q.minOut, q.decOut, 6) + (q.t.outIsEth ? " ETH" : " USDC"),
      status: "pending",
    };
    addHistory(entry);
    sayLink("Sent. Waiting to be mined…", net.explorer + "/tx/" + sent.hash, "view", "warn");
    // Wait until a little after the trade's deadline at most. If it is still
    // not mined by then, leave it "pending"; the app checks it again later.
    const waitMs = (deadline - nowSec() + 120) * 1000;
    let receipt = null;
    try { receipt = await sent.wait(1, waitMs); } catch (e) {
      receipt = e && e.receipt;
      if (!receipt) {
        sayLink("Not mined yet. It will cancel itself after its deadline; the list updates when it settles.", net.explorer + "/tx/" + sent.hash, "check", "warn");
        await refreshBalances();
        return;
      }
    }
    entry.status = receipt && receipt.status === 1 ? "done" : "failed";
    updateHistory(entry);
    if (entry.status === "done") sayLink("Trade done ✓", net.explorer + "/tx/" + sent.hash, "view on explorer", "ok");
    else sayLink("The trade failed on the chain (only the network fee was spent).", net.explorer + "/tx/" + sent.hash, "details", "err");
    $("amountIn").value = "";
    state.quote = null;
    await refreshBalances();
  }

  // Called on every key press in the amount box: throw away the old quote at
  // once (so an old number can never sit next to a new amount), then re-quote.
  function onAmountTyped() {
    state.quoteSeq++; // any quote still on its way is now out of date
    state.quote = null;
    say("");
    render();
    if ($("amountIn").value.trim()) $("outText").textContent = "…";
    requoteSoon();
  }

  // Fill in the largest amount you can trade (keeping some ETH for fees).
  function onMax() {
    if (!state.balances) { say("Connect MetaMask to see your balance.", "warn"); return; }
    const net = state.net;
    if (state.side === "sell") {
      const reserve = ethers.parseEther(net.gasReserveEth);
      const v = state.balances.eth > reserve ? state.balances.eth - reserve : 0n;
      $("amountIn").value = v > 0n ? ethers.formatEther(v) : "";
    } else {
      $("amountIn").value = state.balances.usdc > 0n ? ethers.formatUnits(state.balances.usdc, net.usdc.decimals) : "";
    }
    onAmountTyped();
  }

  // ---------------------------------------------------------------- history

  // The storage key for this network + account's trade list.
  function historyKey() { return "history:" + (state.net && state.net.chainId) + ":" + (state.account || "none"); }

  // Add a trade to the top of the list and save it.
  function addHistory(entry) {
    const list = loadSetting(historyKey(), []);
    list.unshift(entry);
    saveSetting(historyKey(), list.slice(0, 50));
    renderHistory();
  }

  // Update a saved trade's status (pending -> done / failed).
  function updateHistory(entry) {
    const list = loadSetting(historyKey(), []);
    const i = list.findIndex((e) => e.hash === entry.hash);
    if (i >= 0) list[i] = entry;
    saveSetting(historyKey(), list);
    renderHistory();
  }

  // Trades still marked "pending" (for example because the page was closed
  // before they were mined): ask the chain what happened to them.
  async function settlePendingHistory() {
    const net = state.net, key = historyKey();
    const list = loadSetting(key, []);
    const pending = list.filter((e) => e.status === "pending" && /^0x[0-9a-fA-F]{64}$/.test(e.hash));
    if (!pending.length) return;
    let changed = false;
    for (const e of pending) {
      try {
        const r = await state.readProvider.getTransactionReceipt(e.hash);
        if (r) { e.status = r.status === 1 ? "done" : "failed"; changed = true; }
      } catch (err) { /* try again next time */ }
    }
    if (changed && state.net === net && historyKey() === key) { saveSetting(key, list); renderHistory(); }
  }

  // Draw the trade list. Built with textContent (never innerHTML) so nothing
  // stored can ever run as code on the page.
  function renderHistory() {
    const ul = $("history");
    ul.textContent = "";
    if (!state.net) return;
    const list = loadSetting(historyKey(), []);
    if (!list.length) { const li = document.createElement("li"); li.className = "muted"; li.textContent = "No trades yet."; ul.appendChild(li); return; }
    for (const e of list) {
      const li = document.createElement("li");
      const when = new Date(e.time).toLocaleString();
      const tag = document.createElement("b");
      tag.className = e.side === "buy" ? "good" : "bad";
      tag.textContent = e.side === "buy" ? "BUY " : "SELL ";
      li.appendChild(tag);
      li.appendChild(document.createTextNode(e.pay + " → " + e.get + " · " + e.status + " · " + when + " · "));
      if (/^0x[0-9a-fA-F]{64}$/.test(e.hash)) {
        const a = document.createElement("a");
        a.href = state.net.explorer + "/tx/" + e.hash; a.target = "_blank"; a.rel = "noopener noreferrer"; a.textContent = "tx";
        li.appendChild(a);
      }
      ul.appendChild(li);
    }
  }

  // ---------------------------------------------------------------- chart

  // Settings for each chart timeframe, for both price sources.
  const TIMEFRAMES = {
    "15m": { coinbase: 900, okx: "15m" },
    "1h": { coinbase: 3600, okx: "1H" },
    "6h": { coinbase: 21600, okx: "6H" },
    "1d": { coinbase: 86400, okx: "1D" },
  };

  // Download candles, trying Coinbase first and OKX second.
  async function fetchCandles(tf) {
    const pair = CFG.chartPair, t = TIMEFRAMES[tf];
    const sources = [
      ["Coinbase " + pair.coinbase, "coinbase", "https://api.exchange.coinbase.com/products/" + pair.coinbase + "/candles?granularity=" + t.coinbase],
      ["OKX " + pair.okx, "okx", "https://www.okx.com/api/v5/market/candles?instId=" + pair.okx + "&bar=" + t.okx + "&limit=300"],
    ];
    for (const [label, kind, url] of sources) {
      try {
        const ctrl = new AbortController();
        const timer = setTimeout(() => ctrl.abort(), 8000);
        const res = await fetch(url, { signal: ctrl.signal, cache: "no-store" });
        clearTimeout(timer);
        if (!res.ok) continue;
        const candles = S.parseCandles(kind, await res.json());
        if (candles.length) return { label, candles };
      } catch (e) { /* try the next source */ }
    }
    return null;
  }

  // Create the chart once (dark theme, like TradingView).
  function makeChart() {
    const LW = window.LightweightCharts;
    const el = $("chart");
    const chart = LW.createChart(el, {
      autoSize: true,
      layout: { background: { color: "#1e222d" }, textColor: "#d1d4dc" },
      grid: { vertLines: { color: "#2a2e39" }, horzLines: { color: "#2a2e39" } },
      timeScale: { timeVisible: true, borderColor: "#2a2e39" },
      rightPriceScale: { borderColor: "#2a2e39" },
      handleScroll: { vertTouchDrag: false },
    });
    const series = chart.addCandlestickSeries({
      upColor: "#26a69a", downColor: "#ef5350", borderVisible: false, wickUpColor: "#26a69a", wickDownColor: "#ef5350",
    });
    state.chart = { chart, series };
  }

  // Load candles for the chosen timeframe and draw them.
  async function loadChart() {
    if (!state.chart) makeChart();
    $("chartSource").textContent = "loading…";
    const got = await fetchCandles(state.timeframe);
    if (!got) { $("chartSource").textContent = "unavailable"; return; }
    state.chart.series.setData(got.candles);
    state.chart.chart.timeScale().fitContent();
    state.ethUsd = got.candles[got.candles.length - 1].close;
    $("chartSource").textContent = got.label;
    drawPoolLine();
  }

  // Draw a dotted line at the Uniswap pool price, so you can see how far the
  // pool is from the wider market (very far on test networks).
  function drawPoolLine() {
    if (!state.chart) return;
    if (state.poolLine) { state.chart.series.removePriceLine(state.poolLine); state.poolLine = null; }
    const p = state.quote && state.quote.poolPrice;
    if (!p || !Number.isFinite(p)) return;
    state.poolLine = state.chart.series.createPriceLine({ price: p, color: "#f5a623", lineWidth: 1, lineStyle: 2, axisLabelVisible: true, title: "pool" });
  }

  // ---------------------------------------------------------------- drawing

  // Show the right warning banner for the chosen network.
  function renderBanners() {
    const net = state.net;
    $("realBanner").hidden = !net.isRealMoney;
    $("testBanner").hidden = net.isRealMoney;
    $("realConfirmRow").hidden = !net.isRealMoney;
    $("capText").textContent = net.maxTradeUsd == null ? "no cap" : "$" + net.maxTradeUsd;
    const f = $("faucetLinks"); f.textContent = "";
    (net.faucets || []).forEach((x, i) => {
      if (i) f.appendChild(document.createTextNode(" · "));
      const a = document.createElement("a"); a.href = x.url; a.target = "_blank"; a.rel = "noopener noreferrer"; a.textContent = x.name;
      f.appendChild(a);
    });
  }

  // Redraw every number and the button text from the current state.
  function render() {
    const net = state.net; if (!net) return;
    const buying = state.side === "buy";
    $("sideBuy").classList.toggle("on", buying);
    $("sideSell").classList.toggle("on", !buying);
    $("payToken").textContent = buying ? "USDC" : "ETH";
    const q = state.quote;
    if (q) {
      const outSym = q.t.outIsEth ? " ETH" : " USDC";
      $("outText").textContent = S.formatAmount(q.amountOut, q.decOut, 6) + outSym;
      $("minText").textContent = S.formatAmount(q.minOut, q.decOut, 6) + outSym;
      $("feeText").textContent = (q.fee / 10000).toFixed(2) + "%";
      const imp = $("impactText");
      imp.textContent = q.impact == null ? "unknown" : (q.impact / 100).toFixed(2) + "%";
      imp.className = q.impact == null || q.impact > CFG.priceImpactWarnBps ? "warn" : "";
      $("poolPrice").textContent = q.poolPrice ? "pool: 1 ETH ≈ " + q.poolPrice.toFixed(2) + " USDC" : "-";
    } else {
      ["outText", "minText", "feeText", "impactText"].forEach((id) => { $(id).textContent = "-"; });
    }
    drawPoolLine();

    const btn = $("actionBtn");
    btn.className = "btn primary wide " + (buying ? "buy" : "sell");
    let label, disabled = state.busy;
    if (!state.wallet) { label = "Open in MetaMask to trade"; disabled = true; }
    else if (!state.account) label = "Connect MetaMask";
    else if (state.walletChainId !== net.chainId) label = "Switch MetaMask to " + net.label.replace(/\s*\(.*\)$/, "");
    else {
      label = buying ? "Buy ETH" : "Sell ETH";
      const reason = blockReason(q);
      if (reason) { disabled = true; if (q && !state.busy) say(reason, "warn"); }
    }
    if (state.busy) label = "Working…";
    btn.textContent = label;
    btn.disabled = disabled;
    // No network switching while a trade is in progress.
    $("networkSel").disabled = state.busy;
  }

  // Show the "open in MetaMask" banner with a link for this exact page.
  function showNoWallet() {
    $("noWallet").hidden = false;
    $("deepLink").href = S.metamaskDeepLink(location.href);
  }

  // Make the little button groups (slippage, chart timeframe).
  function buildButtonGroup(containerId, items, current, onPick) {
    const box = $(containerId);
    box.textContent = "";
    items.forEach(([value, text]) => {
      const b = document.createElement("button");
      b.type = "button"; b.className = "seg-btn" + (value === current ? " on" : ""); b.textContent = text;
      b.addEventListener("click", () => {
        [...box.children].forEach((c) => c.classList.remove("on"));
        b.classList.add("on");
        onPick(value);
      });
      box.appendChild(b);
    });
  }

  // ---------------------------------------------------------------- start

  // Set everything up when the page opens.
  async function init() {
    if (!ethers || !S || !CFG) { document.body.textContent = "The app files did not load. Reload the page."; return; }
    const sel = $("networkSel");
    for (const [key, n] of Object.entries(CFG.networks)) {
      const o = document.createElement("option"); o.value = key; o.textContent = n.label; sel.appendChild(o);
    }
    const saved = loadSetting("network", CFG.defaultNetwork);
    sel.value = CFG.networks[saved] ? saved : CFG.defaultNetwork;
    sel.addEventListener("change", () => selectNetwork(sel.value));

    state.slippageBps = loadSetting("slippage", CFG.defaultSlippageBps);
    if (!CFG.slippageChoicesBps.includes(state.slippageBps)) state.slippageBps = CFG.defaultSlippageBps;
    buildButtonGroup("slipBtns", CFG.slippageChoicesBps.map((b) => [b, (b / 100) + "%"]), state.slippageBps, (b) => {
      state.slippageBps = b; saveSetting("slippage", b); requoteSoon(0);
    });
    buildButtonGroup("tfBtns", Object.keys(TIMEFRAMES).map((k) => [k, k]), state.timeframe, (tf) => { state.timeframe = tf; loadChart(); });

    $("sideBuy").addEventListener("click", () => { state.side = "buy"; $("amountIn").value = ""; state.quote = null; say(""); render(); });
    $("sideSell").addEventListener("click", () => { state.side = "sell"; $("amountIn").value = ""; state.quote = null; say(""); render(); });
    $("amountIn").addEventListener("input", onAmountTyped);
    $("maxBtn").addEventListener("click", onMax);
    $("actionBtn").addEventListener("click", onAction);
    $("connectBtn").addEventListener("click", () => connectWallet().catch((e) => say(friendlyError(e), "err")));
    $("realConfirm").addEventListener("change", render);
    $("clearHist").addEventListener("click", () => { saveSetting(historyKey(), []); renderHistory(); });

    state.wallet = await discoverWallet();
    if (!state.wallet) showNoWallet();
    else {
      // Keep up with changes made inside MetaMask itself.
      state.wallet.on && state.wallet.on("accountsChanged", (a) => { setAccount(a && a[0]); refreshBalances(); requoteSoon(0); });
      state.wallet.on && state.wallet.on("chainChanged", (c) => { state.walletChainId = parseInt(c, 16); render(); });
      // If this site was connected before, pick the account up silently.
      try {
        const a = await state.wallet.request({ method: "eth_accounts" });
        if (a && a[0]) { setAccount(a[0]); state.walletChainId = parseInt(await state.wallet.request({ method: "eth_chainId" }), 16); }
      } catch (e) { /* not connected yet */ }
    }
    try { makeChart(); } catch (e) { $("chartSource").textContent = "chart failed to start"; }
    await selectNetwork(sel.value);
    loadChart();
    // Keep balances fresh while the page is open.
    setInterval(() => { if (!state.busy && document.visibilityState === "visible") refreshBalances(); }, 30000);
  }

  init();
})();

# Pocket Swap: buy and sell ETH from your phone with MetaMask

A small web page you open **inside the MetaMask app** on your phone. Connect
your wallet, then buy ETH with USDC or sell ETH for USDC. Every trade is a
swap on **Uniswap v3** on the **Base** network, and MetaMask asks you to
confirm every one.

## Read this first (honest bits)

* **This is not OKX.** MetaMask cannot trade on OKX (or any exchange that holds
  your coins for you). Pocket Swap trades on Uniswap, a decentralised exchange:
  the coins go straight from your wallet into the pool and back.
* **It starts on a TEST network** (Base Sepolia). Test coins are free and worth
  nothing. Test pool prices are often far from real prices (when checked on
  2026-12-03 the test pool priced ETH near $2,900 while the real price was near
  $1,580). That is normal for a test network.
* **"Base (REAL money)" uses real ETH and USDC.** A confirmed trade cannot be
  undone. The app caps a single real trade at **$200** until you change
  `maxTradeUsd` in `config.js`.
* **Costs on every trade:** the Uniswap pool fee (0.01%–1%, shown before you
  trade, usually 0.05% for ETH/USDC), the network fee (on Base usually well
  under $0.05), and price slippage (you choose the limit; 0.5% by default).
* **The app never sees your keys or seed phrase.** It has no server-side code
  and stores nothing except your settings and a list of your trades in your
  own browser. Never type your seed phrase into any website.
* A trade can still fail on the chain (for example, if the price moves past
  your slippage limit). You then lose only the network fee, never the coins.

## What it does

| You do | The app does |
| --- | --- |
| Pick **Buy ETH** or **Sell ETH**, type an amount | Asks Uniswap for a price in every fee tier and shows the best one, the least you will get after slippage, the price impact, and the network fee |
| Press **Buy ETH** (first time) | MetaMask asks you to let Uniswap spend **exactly** that much USDC (never an unlimited amount) |
| Press **Buy/Sell** | Gets a fresh price, re-checks every safety rule, and hands the swap to MetaMask for you to confirm |
| Wait a few seconds | Shows "Trade done" with a link to the block explorer, and adds it to your trade list |

Safety rules it checks before MetaMask even opens:

* the contracts on the chain match `config.js` (right symbol and decimals);
* you have enough coins, and keep a little ETH for the network fee;
* price impact is below 15% (warns above 1%);
* on the real network: the $200 cap and a "this is real money" tick box;
* the trade cancels itself if not mined within 10 minutes.

The chart shows the wider ETH price from Coinbase (or OKX if Coinbase is
unavailable). The orange dotted "pool" line is the Uniswap pool's price, so you
can see how far apart they are.

## Try it on your computer (2 minutes)

You need Python 3 (already on a Raspberry Pi and on most Macs) and the
MetaMask browser extension.

* **Windows:** double-click `start.bat`
* **Mac / Linux / Raspberry Pi:** run `./start.sh`

Then open **http://localhost:8080** in the browser that has MetaMask.

## Use it on your phone

### Option A: at home, same Wi-Fi (no setup)

1. Run `start.bat` / `./start.sh` on your PC or Raspberry Pi. It prints an
   address like `http://192.168.1.23:8080`.
2. On your phone open the **MetaMask app → Browser** (the globe icon at the
   bottom) and type that address.

This only works while the phone is on the same Wi-Fi as the computer.

### Option B: anywhere ("on the go"): put it on free HTTPS hosting

The app is just files with no secrets, so any static web host works. The
simplest free ones:

* **Netlify Drop:** go to https://app.netlify.com/drop and drag the `webapp`
  folder onto the page. You get an `https://….netlify.app` address.
* **Cloudflare Pages** or **GitHub Pages** work the same way. (GitHub Pages on
  a *private* repo needs a paid GitHub plan.)

Then on your phone, open the MetaMask app → Browser → type the address, and
bookmark it in MetaMask. If you open the address in Safari or Chrome instead,
the page shows an **Open in MetaMask** button that jumps into the MetaMask app.

> Hosting it publicly is safe in the sense that the page holds no keys or
> secrets, but anyone with the link can open the page. They still need their
> own wallet to trade, so they can never touch your coins.

## Getting test coins

* Test ETH on Base Sepolia: see the faucet list at https://docs.base.org/get-started/get-funds
* Test USDC on Base Sepolia: https://faucet.circle.com/ (choose Base Sepolia)

## Changing things

Everything you are likely to change is in `config.js`, with a comment on each
line: the real-money cap, slippage choices, price-impact limits, the trade
deadline, and the default network.

Contract addresses come from the official Uniswap and Circle pages (linked at
the top of `config.js`). The app also checks them on the chain each time it
loads, and refuses to trade if anything looks wrong.

## Files

| File | What it is |
| --- | --- |
| `index.html` | The page layout |
| `style.css` | The dark, TradingView-like look |
| `config.js` | Networks, contract addresses and safety limits |
| `swap.js` | The maths and the exact Uniswap transactions (no internet, easy to test) |
| `app.js` | Buttons, MetaMask, quotes, chart, trade list |
| `serve.py`, `start.bat`, `start.sh` | Tiny local web server for testing |
| `vendor/` | ethers 6.13.5 and Lightweight Charts 4.2.3, copied in so the page never loads code from other sites |
| `tests/` | Developer tests (not needed to use the app) |

## Tests (for developers)

```sh
cd webapp/tests
npm install
npm test                          # maths + transaction building
npx hardhat node --port 8545      # in a second terminal
npx playwright install chromium   # once
npm run e2e                       # real Uniswap contracts on a private chain, driven through the page
```

The end-to-end test deploys the real Uniswap v3 contracts (from Uniswap's own
npm packages) to a private chain, then uses the page in a phone-sized headless
browser to: connect, cancel in "MetaMask", sell ETH, buy ETH (with the approve
step), and check that the chain refuses a trade below the minimum or past its
deadline, and that the real-money cap and tick box block trades.

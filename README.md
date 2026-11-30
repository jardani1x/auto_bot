# auto_bot

A **paper-trading** crypto bot plus a local web dashboard. It reads live prices from the
Uniswap V3 WETH/USDC 0.05% pool on **Base** (or from **OKX**, see below), decides trades with a simple strategy, runs every
trade through risk limits, and records the trades it *would* make in a local SQLite database.

**It never signs or sends a transaction.** There is no setting for a private key, the RPC client
only allows read methods (`eth_call`, `eth_chainId`, `eth_blockNumber`), `TRADING_MODE=live` is
refused at startup, and a test fails if signing code appears in the package.

![dashboard](docs/dashboard.png)

## One-click start

| System | How |
| --- | --- |
| Windows | Double-click **`start.bat`** (or run `start.bat` in a terminal) |
| macOS / Linux | Run **`./start.sh`** in a terminal |

The launcher:

1. Looks for Python 3.10 or newer. If it is missing it **asks first**, then installs it:
   Windows uses `winget` for your user account only (no admin); macOS uses Homebrew; Linux uses
   `apt`, `dnf`, `pacman` or `zypper` (these need `sudo`, so they ask for your password). If none of
   those is available it tells you where to download Python and stops.
2. Creates the `.venv` virtual environment if it is not there.
3. Installs the libraries into `.venv` if any are missing, or if `pyproject.toml` changed since the
   last install. Otherwise it skips straight to step 4.
4. Starts the dashboard (a second window on Windows, in the background on macOS/Linux), opens
   http://127.0.0.1:8000 in your browser, and runs the bot. Ctrl+C stops the bot; on macOS/Linux it
   also stops the dashboard, on Windows close the "autobot dashboard" window.

Anything after the launcher name is passed to the bot, so `start.bat --simulate` or
`./start.sh --simulate` runs on offline demo prices. Set `AUTOBOT_NO_DASHBOARD=1`,
`AUTOBOT_NO_BROWSER=1` or `AUTOBOT_NONINTERACTIVE=1` (never ask, never pause) to change the defaults.

## Manual setup

Works on **Windows, macOS and Linux** with Python 3.10 or newer. CI runs the tests on all three.

**Windows (PowerShell or Command Prompt)**

```powershell
cd "C:\path\to\auto_bot"
py -m venv .venv
.venv\Scripts\activate
# PowerShell may block activate.ps1 the first time; if so run once:
#   Set-ExecutionPolicy -Scope CurrentUser RemoteSigned
pip install -e ".[dev]"
```

**macOS / Linux**

```bash
cd /path/to/auto_bot
python3 -m venv .venv
source .venv/bin/activate
pip install -e ".[dev]"
```

Then, the same on every OS (with the virtual environment active):

```bash
autobot verify          # checks the RPC, the pool's tokens and fee, prints one live price
autobot run             # starts the paper bot (Ctrl+C to stop)
autobot dashboard       # in a second terminal, then open http://127.0.0.1:8000
```

`python -m autobot <command>` does the same thing if you prefer not to install the command
(`pip install -r requirements.txt` instead of `pip install -e ".[dev]"`).

No network or just want to see it move? `autobot run --simulate` uses an offline
random-walk feed. The dashboard shows a "simulated" banner whenever that is the price source.
Simulated and live runs should use different `DB_PATH`s so their histories don't mix.

To change settings, copy `.env.example` to `.env` and edit it. `.env` is git-ignored.
`.env` and a relative `DB_PATH` are read from the folder you run the command in, so start the bot
and the dashboard from the same folder. Both print the full database path on startup so you can check.

## Using OKX prices

Put `FEED=okx` in your `.env` (copy `.env.example` first), then start as usual with `start.bat`
or `./start.sh`. The bot then reads the **ETH-USDT** mid price from OKX's public ticker
(`GET /api/v5/market/ticker`), which needs **no account and no API key**. Trades are still paper
trades in the local database. Fees switch to OKX's model: `OKX_TAKER_FEE_PCT` (default 0.1%, a guess
for the regular tier) and no gas. USDT is counted as 1 USD.

OKX history is kept in `data/autobot-okx.sqlite3`, separate from the Base DEX history.
If `autobot verify` cannot reach `www.okx.com` from your region, set `OKX_BASE_URL` (for example
`https://my.okx.com`).

Placing orders on OKX's demo-trading exchange (with a demo API key) is the next step and is not in
this version. No OKX API key is read or used anywhere yet.

## How it works

```
price feed ──► strategy ──► risk manager ──► paper broker ──► SQLite ◄── dashboard
(slot0 read)   (long/flat)   (caps, kill)     (simulated fill)  (trades, equity, events)
```

| Module | Job |
| --- | --- |
| `autobot/prices.py` | Reads `slot0` from the pool and converts `sqrtPriceX96` to USDC per WETH with exact fractions. On startup checks the chain id, the pool's `token0`/`token1`/`fee` and the token decimals, and refuses to run on any mismatch. |
| `autobot/strategy.py` | SMA crossover: long when the fast average is above the slow one, flat otherwise. **A placeholder to exercise the plumbing, not a strategy expected to make money.** |
| `autobot/risk.py` | Sizes orders and enforces the limits below. |
| `autobot/broker.py` | `PaperBroker` fills at mid ± slippage, charges the pool fee and a gas estimate. `LiveBroker` is a stub that raises, with design notes. |
| `autobot/portfolio.py` | Cash, position, average entry, realized and unrealized P&L, fees. |
| `autobot/db.py` | SQLite (WAL). The trades table is the source of truth; the portfolio is rebuilt by replaying it, so a restart loses nothing. |
| `autobot/dashboard/` | FastAPI app and a single HTML page, refreshes every 5 seconds. |

### Risk limits (built to carry over to a real bot wallet later)

| Setting | Default | What it does |
| --- | --- | --- |
| `MAX_TRADE_USD` | 50 | Largest single trade. Bigger moves are split across ticks. |
| `MAX_POSITION_USD` | 300 | Largest WETH position, at the current price. |
| `TARGET_POSITION_USD` | 200 | How much the strategy holds when long. |
| `DAILY_LOSS_LIMIT_USD` | 50 | When today's P&L (UTC day) hits this, the kill switch trips and stays on until a human clears it. |
| `MAX_PRICE_JUMP_PCT` | 10 | A tick that moves more than this is ignored. If 3 ticks in a row agree on the new level it is accepted, so a real crash cannot lock the bot out. |
| Kill switch | off | Button on the dashboard, or `python -m autobot kill "reason"` / `python -m autobot unkill`. Blocks all trading. |

### Fill model and its guesses

A paper fill is `mid × (1 ± SLIPPAGE_BPS)`, plus the pool fee (0.05% of notional) and `GAS_COST_USD`
per trade. `SLIPPAGE_BPS=10` and `GAS_COST_USD=0.02` are **guesses**; for $50 trades on this pool real
price impact is likely smaller than 10 bps, so paper results are probably slightly pessimistic.
Mid price comes from `slot0`, which a large swap in the same block can move; that is fine for paper
trading but a live version should quote with Uniswap's QuoterV2 instead.

## Dashboard security

The dashboard has no login, so it only binds to `127.0.0.1` (other values are refused). It also
rejects requests whose `Host` is not `127.0.0.1`/`localhost` (blocks DNS-rebinding) and refuses
cross-origin POSTs, so a web page you visit cannot flip the kill switch.

## Before any real trading (not implemented)

See the `LiveBroker` docstring in `autobot/broker.py`. In short: a **separate bot wallet** holding
only what you can afford to lose (never your main MetaMask), its key in an encrypted keystore
(never in git or a plain `.env`), every order still through `RiskManager`, quotes from QuoterV2
with `amountOutMinimum` set, token approvals limited to the per-trade cap, and on-chain fills
recorded instead of quotes.

**This repo is public.** Never commit `.env`, keystores, seed phrases or RPC URLs that contain API keys.

## Tests

```bash
pytest
```

The tests use fake RPC responses (ABI-encoded like a real node), so they run offline. They include
a subprocess test that runs the real command line. GitHub Actions runs lint, tests and a CLI smoke
test on Ubuntu, Windows and macOS with Python 3.10 and 3.13 (`.github/workflows/tests.yml`).

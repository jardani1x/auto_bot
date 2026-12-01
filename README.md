# auto_bot

A **paper-trading** crypto bot plus a local web dashboard. It reads live prices from the
Uniswap V3 WETH/USDC 0.05% pool on **Base** (or from **OKX**, see below), decides trades with a simple strategy, runs every
trade through risk limits, and records the trades it *would* make in a local SQLite database.

**It never signs or sends a transaction.** There is no setting for a private key, the RPC client
only allows read methods (`eth_call`, `eth_chainId`, `eth_blockNumber`), `TRADING_MODE=live` is
refused at startup, and a test fails if signing code appears in the package.

![dashboard](docs/dashboard.png)

**New to the code?** Read [docs/BEGINNERS_GUIDE.md](docs/BEGINNERS_GUIDE.md): which file does what,
safe ways to change things, and a glossary. Every function has a plain-English comment, and a test
fails if one is missing.

## Raspberry Pi

Use a Pi 4 or 5 with the 64-bit Raspberry Pi OS, then:

```bash
git clone https://github.com/jardani1x/auto_bot.git
cd auto_bot
./start.sh            # installs what is missing, then starts the dashboard and the bot
```

The dashboard only answers on the Pi itself (it has no password and controls the kill switch).
To see it from your laptop, run this on the laptop, then open http://127.0.0.1:8000:

```bash
ssh -L 8000:127.0.0.1:8000 pi@raspberrypi.local
```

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

## Strategy lab (research, recommends only)

The lab tests trading ideas on real OKX price history and logs **every** result, including
why each failure failed. It never changes what the bot trades; that stays your decision.

```bash
autobot research fetch --days 365     # download 1-hour ETH-USDT candles from OKX (public, no key)
autobot research run                  # test every strategy, log results, write data/research/report-ETH-USDT.md
autobot research lessons              # what all runs so far have taught
```

Options: `--inst BTC-USDT` (another market, for both `fetch` and `run`), `--days 1460` (4 years),
`--only calm_trend,tsmom` (test a shortlist; buy-and-hold is always included as the benchmark) and
`--drop-last-days 365` (leave out the most recent year). The report also shows the settings each
strategy picked in its last window, which you can copy into `.env`.

Why `--drop-last-days`: if you pick a shortlist *after* looking at a year of results, judging that
shortlist on the same year again would flatter it. Testing on the years before it, and on another
market, is a fairer second test. The luck check then counts only the shortlist's variations,
which is fair only because the data is new to them.

How a strategy is judged (walk-forward):
1. The first half of the history is for tuning. The second half is split into 4 windows.
2. For each window the lab picks the strategy's best settings using only earlier data, then trades
   them on that window it has never seen. Only these unseen-data results count.
3. A strategy **passes** only if, on unseen data, it makes money after OKX fees and slippage, beats
   simply holding on a risk-adjusted basis, trades at least 10 times, stays within a 35% drawdown,
   and passes the luck check (deflated Sharpe ratio >= 0.95, Bailey & Lopez de Prado 2014), which
   accounts for how many variations were tried.

Every failure gets plain-English reasons: loses money, only loses because of fees, overfit,
too few trades, worse than holding, drawdown too deep, or could be luck. Results are logged in
`data/research/runs.sqlite3`; re-running on the same data is skipped unless you pass `--force`.
A strategy type that fails 3+ times for the same main reason and never passes is marked retired.

Candidates: time-series momentum (Moskowitz, Ooi & Pedersen 2012), volatility-scaled momentum
(Moreira & Muir 2017), Donchian breakout, short-term mean reversion, the bot's current moving-average
crossover, and buy-and-hold as the benchmark. Expect most to fail on real data: published edges
shrink after publication (McLean & Pontiff 2016) and fees matter a lot at small trade sizes.

Three of the candidates are this project's own combinations, added to be tested, not trusted:
`trend_vote` (several momentum lookbacks vote, so no single lookback has to be guessed),
`calm_trend` (momentum only when the price path is clean, measured by Kaufman's efficiency ratio,
to sit out choppy markets) and `squeeze_breakout` (buy an upside breakout only after an unusually
quiet spell). The building blocks are all known; being a new combination is not evidence of an edge.
Adding them also makes the luck check stricter for every strategy, because more variations were tried.

After all four trend strategies failed on 3 years of BTC, four candidates were added that do **not**
ask "has the price been going up?": `weekday_season` (hold only on days of the week that clearly made
money over recent months, re-learned from past data every hour), `vol_regime` (hold only while the
market is calmer than usual), `crash_rebound` (buy after a sharp fall from the recent high, sell after
a fixed time) and `chop_reversion` (buy dips only while the market is choppy, the mirror image of
`calm_trend`). Hour-of-day effects were not added: holding only certain hours means about one round
trip a day, roughly 0.24% a day in fees, which no published hourly effect comes close to covering.

First real result (2026-12-01, 4 years of OKX hourly data, tested on Dec 2024 to Dec 2026, 78
variations in total): **none of the 13 passed on BTC or ETH.** The best new one, `weekday_season`,
made +9.9% on ETH while holding lost 54%, but lost 9.5% on BTC and failed the luck check on both.

Round 3 (2026-12-01, your goal: at least +5% after fees and 40% winning trades on unseen data): ten
more ideas, three of which compare BTC with ETH (`--other`). The report now shows each strategy's
**win rate** (share of buy-then-sell trades that made money after fees) and whether it cleared that
bar (`--min-return 5 --min-win-rate 40`, the defaults). Result over 118 variations: **no strategy
passed the lab**. Five cleared the bar on one market only, and each had 2 to 145 trades; four of them
were about break-even or worse without their single best trade. The strongest, `relative_strength`
on ETH (+104%, 10 trades, 50% wins, luck check 0.15), lost 17% when the same rule was run on BTC.
A high win rate alone means little: `mean_reversion` won 68% of its ETH trades and still lost 57%.

```bash
autobot research run --inst ETH-USDT --other BTC-USDT   # all strategies, incl. the two-coin ones
autobot research run --inst BTC-USDT --other ETH-USDT
```

Round 4 (2026-12-01): eleven ideas that use information the earlier ones ignored (each hour's high and
low, the shape of recent returns, round-number prices, the weekend CME futures gap, how BTC and ETH
move together). 158 variations in total; **still no strategy passed the lab.** Two cleared your bar on
both coins, and were then checked further:

- `cme_gap_fill` (BTC +20%, ETH +40%, 73-74% wins) lost money with every setting in 2022-2024, and
  running the same rule at the other 167 hours of the week put the real CME time only around 40th.
  Read: a weekend dip-buy that happened to suit 2025-2026, not a CME effect.
- `lower_wick_reversal` with a 24-hour hold (BTC +18%, ETH +12%, 57-62% wins) made money in both
  halves of the 4 years on both coins, and the same plunge WITHOUT the wick lost 48% (BTC) and 71% (ETH)
  in the second half. This is the most consistent result so far, but with 10-36 trades per half and a
  luck check of 0.02-0.05 it is a candidate to watch, not a proven edge.

How the lab itself was checked: on 20 synthetic random walks (no edge exists) it produced 0 false
passes out of 100 verdicts; on synthetic trending data it found the momentum strategy in 9 of 10 cases;
it labels a strategy "overfit" when the trend exists only in the tuning half, and "only loses because
of fees" when a profitable-before-fees strategy is run with high costs.

## Paper-trading lower_wick (recommended to watch)

`lower_wick` buys after an hour that plunged (its low was more than 3 times the usual hourly move
below the last close) but then closed in the top 30% of the hour's range, and sells 24 hours later.
It is the lab's most consistent candidate: on 4 years of OKX data it made money in both halves on
both BTC and ETH, and the same plunge without the wick lost heavily. It still **failed the luck check**
(0.02-0.05, 0.95 needed) with only 10-36 trades per half, so treat paper trading as the real test.

```
FEED=okx
STRATEGY=lower_wick
# OKX_INST_ID=BTC-USDT     # the default is ETH-USDT
```

The live decision is made by the same signal function and holding rule the lab tested (tests check
they agree hour by hour, including when signals arrive while already holding). At the end of each
hour the bot asks OKX for that hour's official candle; if OKX has not published it yet it asks again
for up to 5 minutes, then uses the prices it saw itself (the Events table says which). Hours missed
while the bot was off are downloaded in one go when it comes back. On startup it loads about 18 days
of hourly OKX candles so it can decide straight away. Trades go into
`data/autobot-okx-lower_wick.sqlite3`. Expect few trades: about one or two a month per coin.

**An independent re-test (2026-12-01) found no evidence of a real edge.** It reproduced the lab's
numbers exactly, then showed:
- Removing the best 3 trades makes every coin-and-half negative; no average trade is
  statistically different from zero.
- Buying one hour later than the signal roughly halves BTC's second-half profit and turns ETH's
  negative; with double fees (0.24% per side) ETH loses in both halves.
- Against 2,000 random entries with the same number of trades, only BTC's second half stands out
  (99th percentile); the other three sit inside the random range.
- It is in the market about 3% of the time, so "beating buy and hold" in 2025-2026 mostly means
  being in cash during a crash. In the 2023-2024 bull market it trailed holding by over 450 points.
Treat it as an experiment to watch with fake money, nothing more. The settings were not re-tuned
after these checks, because tuning on data already seen would only make the backtest look better.

## Paper-trading calm_trend

`calm_trend` was the lab's best near-miss on ETH-USDT: +12.5% on unseen data while holding lost
15%, but it **failed the luck check**, so it is not proven. To watch it with fake money, put these
lines in `.env` and start the bot as usual:

```
FEED=okx
STRATEGY=calm_trend
# CALM_LOOKBACK_HOURS=168   # [Guess] use the value the lab report picked
# CALM_ER_MIN=0.2           # [Guess] use the value the lab report picked
```

It works on hourly closing prices, so it changes its mind at most once an hour. On startup it loads
the last week or so of hourly OKX prices so it can decide straight away. Its trades go into their
own database (`data/autobot-okx-calm_trend.sqlite3`), so they never mix with the placeholder's.
Delete those lines (or the whole `.env`) to go back to the default.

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

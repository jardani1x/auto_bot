# auto_bot

A simple crypto bot for **OKX** with a small web dashboard that shows every
trade it makes. Works on Windows, Mac, Linux and Raspberry Pi. Nothing to
install except Python.

> **Honest expectations.** This bot does **not** predict prices. An earlier
> version tested 158 price-prediction rules on 4 years of BTC/ETH data and none
> beat OKX's fees. So this bot follows a fixed plan you choose and enforces
> safety limits. Its value is discipline and automation. Your result will mostly
> follow the coin's price: if BTC falls, you lose money.

---

## 1. Start it (2 minutes, no account needed)

1. Install **Python 3.9 or newer**
   - Windows/Mac: <https://www.python.org/downloads/> (on Windows tick
     **"Add python.exe to PATH"**)
   - Raspberry Pi / Linux: usually already installed (`python3 --version`)
2. Download this folder.
3. Start it:
   - **Windows:** double-click `start.bat`
   - **Mac / Linux / Pi:** open a terminal in the folder and run `./start.sh`
4. The first time, it asks a few questions. Just press **Enter** for each one to
   accept the safe defaults: **paper mode** (pretend money, real OKX prices),
   buying 10 USDT of BTC once a day.
5. Your browser opens the dashboard at <http://localhost:8080>.

In paper mode the dashboard also shows **"If you had just bought and held"**:
what your starting money would be worth if you had simply bought the coin on
day one. That is the honest yardstick. If the bot is behind it, the strategy
cost you money compared with doing nothing clever.

Stop the bot with **Ctrl+C** in its window. Start it again any time; it
remembers everything.

## 2. The two strategies

| | **DCA** (default) | **Grid** |
|---|---|---|
| What it does | Buys a fixed USDT amount every N hours. Never sells. | Draws price lines in a range. Buys a slice each time price falls to a line, sells it when price rises one line. |
| Good when | You want to build a position slowly without timing the market. | Price moves up and down sideways inside your range. |
| Bad when | The coin keeps falling (you keep buying a falling coin). | Price falls **below** the range and stays there: slices are stuck at a loss. Or price rises above it: the bot sits in cash. |
| Win rate | Not meaningful (it doesn't sell). | Looks high, because slices only sell at a profit. **That number hides the stuck slices**, so look at "Not yet sold: gain / loss" on the dashboard too. |
| Fees | Tiny (one buy per period). | One buy + one sell per round trip. Setup refuses lines so close that fees would eat the profit. |

Change strategy with `start.bat setup` / `./start.sh setup`.

## 3. Safety (applies in every mode, including real money)

Every order is checked first. If a rule says no, nothing is sent and the reason
appears in the dashboard log.

- `MAX_ORDER_USDT` biggest single order.
- `MAX_DAILY_SPEND_USDT` most spent per day (resets 00:00 UTC).
- `MAX_TOTAL_INVESTED_USDT` most money tied up in coins at once.
- **Bad price guard:** a price older than 5 minutes is ignored; a jump of more
  than 15% between checks must be seen 3 times in a row before the bot trades.
- **After a restart:** the grid buys a slice for every line the price fell
  through while the bot was off (still capped by the daily limit).
- **Only sells what it bought:** coins you already had on OKX are never touched.
- **Emergency stop:** create an empty file named `STOP` in the bot folder. All
  trading pauses immediately; delete the file to resume.
- **Grid stop (optional):** `GRID_STOP_BELOW` sells every slice if price falls
  below it, then the grid pauses until you set a new range.

## 4. Practice with OKX's demo money, then (maybe) real money

There are three modes. Move one step at a time.

| Mode | Money | Needs |
|---|---|---|
| `paper` | Pretend, inside this bot | Nothing |
| `demo` | OKX's practice account | A **demo** API key |
| `live` | **Real** | A real API key **and** typing an unlock sentence |

Run `start.bat setup` / `./start.sh setup`, choose `demo` or `live`, and it
walks you through the key step by step, then tests it. The short version:

1. Log in at okx.com. For demo: top menu **Trade -> Demo trading** first.
2. Profile picture -> **API** -> **Create API key**.
3. Permissions: tick **Read** and **Trade** only. **Never tick Withdraw.**
   Without Withdraw, a leaked key cannot move your coins off OKX.
4. Passphrase: a **new** password you make up (not your login password).
5. Copy the API key and Secret key into setup. The secret is shown only once.

Keys are saved only in the `.env` file on your computer. `.env` is in
`.gitignore`, so it is never uploaded to GitHub.

Common key errors are explained in plain English, for example "This key belongs
to the other environment" means a demo key used in live mode or the reverse.

To check everything without trading: `start.bat check` / `./start.sh check`.

## 5. Running on a Raspberry Pi

```sh
git clone https://github.com/jardani1x/auto_bot.git
cd auto_bot
./start.sh            # first run asks the setup questions
```

To see the dashboard from your phone or PC on the same Wi-Fi, set
`DASHBOARD_HOST=0.0.0.0` in `.env` and open `http://<pi-address>:8080`. The page
is read-only and never shows keys, but anyone on your network can view it.

To keep it running after you log out and start it on boot, create a service:

```sh
sudo tee /etc/systemd/system/autobot.service >/dev/null <<EOF
[Unit]
Description=auto_bot
After=network-online.target
Wants=network-online.target

[Service]
WorkingDirectory=$PWD
ExecStart=/usr/bin/python3 -m autobot run --no-browser
Restart=on-failure
User=$USER

[Install]
WantedBy=multi-user.target
EOF
sudo systemctl enable --now autobot
journalctl -u autobot -f     # watch the log; Ctrl+C stops watching, not the bot
```

Make sure the Pi's clock is right (it is by default when online). A wrong clock
makes OKX reject the key and makes prices look stale.

## 6. All settings

All settings live in `.env` (created from `.env.example`, which explains each
line). Setup edits it for you; you can also edit it in any text editor. Restart
the bot after editing.

## 7. For developers

- Python 3.9+, standard library only (no `pip install`).
- `python -m unittest discover -s tests -t .` runs the tests (no internet needed).
- Code map: `autobot/okx.py` (OKX API), `broker.py` (paper wallet / real orders),
  `strategies.py` (DCA, grid), `safety.py` (limits), `bot.py` (main loop),
  `dashboard.py` + `dashboard.html` (web page), `store.py` (SQLite in `data/`),
  `config.py` (settings), `__main__.py` (commands and setup).
- Each mode and coin pair has its own database file in `data/`, so pretend
  and real trades (or BTC and ETH) never mix.
- If OKX never confirms whether an order went through (e.g. the internet drops
  at the wrong moment), the bot does not retry it, so it can never buy twice.
  It logs the order label so you can check your OKX order history.

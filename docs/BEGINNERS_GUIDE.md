# Beginner's guide to the code

This guide is for changing the bot without being a programmer. Every function in the code has a
short comment (the text in `"""triple quotes"""` right under each `def`) saying what it does in
plain English.

## The 30-second picture

```
 price source ──► strategy ──► risk manager ──► paper broker ──► database ◄── dashboard
 (prices.py)     (strategy.py)   (risk.py)        (broker.py)      (db.py)     (dashboard/)
```

Every 30 seconds (`POLL_SECONDS`) the bot:

1. **Gets a price** from OKX or the Uniswap pool on Base (`prices.py`).
2. **Asks the strategy** whether it wants to hold coins or only cash (`strategy.py`).
3. **Asks the risk manager** how much it may buy or sell, if anything (`risk.py`). This is where the
   per-trade cap, the max position, the daily loss limit and the kill switch live.
4. **Paper trades**: works out the price and fees as if it had traded (`broker.py`). No money moves.
5. **Saves everything** to a database file in the `data` folder (`db.py`).

The dashboard (`dashboard/`) only reads that database and shows it. Its one button is the kill switch.

## Which file does what

| File | What it does | Change it when... |
| --- | --- | --- |
| `.env` (you create it from `.env.example`) | All your settings | You want different limits, price source or speed. **Start here.** |
| `autobot/config.py` | Reads `.env` and checks the values make sense | You add a brand-new setting |
| `autobot/prices.py` | Gets prices (OKX, Uniswap on Base, or fake demo prices) | You want another price source |
| `autobot/strategy.py` | Decides "hold coins" or "hold cash" (`sma_cross`, `calm_trend` or `lower_wick`, chosen with `STRATEGY` in `.env`) | You want the bot to follow a different rule |
| `autobot/risk.py` | Turns the strategy's wish into a safe order size, or says no | You want a new safety rule |
| `autobot/broker.py` | Pretends to execute the order and charges fees | Rarely |
| `autobot/portfolio.py` | Cash, coins, profit and loss maths | Rarely |
| `autobot/db.py` | Saves and loads data | Rarely |
| `autobot/bot.py` | The loop that ties it all together | Rarely |
| `autobot/dashboard/` | The web page | You want to show something new |
| `autobot/research/` | The strategy lab (testing ideas on past prices) | You want to test a new idea |
| `tests/` | Automatic checks that the code still works | After any change, run `pytest` |

## Safe ways to make changes

1. **Settings first.** Most changes need no code: edit `.env`. For example `MAX_TRADE_USD=20`, or
   `FEED=okx` for OKX prices. Restart the bot afterwards.
2. **Test a strategy idea in the lab before using it.** Add it to `autobot/research/strategies.py`
   (copy `tsmom` as a template and add it to the `FAMILIES` list), then run `autobot research run`.
   Only if it **passes** is it worth putting into `strategy.py`.
3. **Run the tests after any code change**: `pytest`. If something turns red, the message says which
   check failed and why.
4. **Use simulated prices to try things quickly**: `autobot run --simulate` (or `start.bat --simulate`).

## Words you will see

| Word | Meaning |
| --- | --- |
| Paper trading | Pretend trading: real prices, fake money. |
| Base / quote coin | In ETH-USDT, ETH is the coin we trade (base) and USDT is what we count money in (quote). |
| Long / flat | Long = holding coins. Flat = holding only cash. |
| Mid price | Halfway between the best buy offer and the best sell offer. |
| Slippage | Paying a little worse than the mid price when you trade. Measured in bps. |
| bps (basis points) | 1 bps = 0.01%. 10 bps = 0.1%. |
| Notional | The dollar size of a trade (amount x price). |
| Realized P&L | Profit or loss locked in by selling. |
| Unrealized P&L | Profit or loss on coins you still hold, if you sold now. |
| Equity | Total account value: cash plus coins at today's price. |
| Drawdown | How far the account has fallen from its highest value. |
| Kill switch | Stops all trading until a human turns it off. |
| Moving average (SMA) | The average of the last N prices. |
| Momentum | "Prices that went up tend to keep going up for a while." |
| Mean reversion | "Prices that fell far below average tend to bounce back." |
| Efficiency ratio | How straight the price path was: net move divided by total distance travelled (0 = zig-zag, 1 = straight line). |
| Volatility squeeze | A spell where prices wobble much less than usual. |
| Backtest | Replaying past prices to see how a strategy would have done. |
| Walk-forward | Tuning on older data, then judging only on later data the strategy never saw. |
| Overfitting | A strategy tuned so tightly to the past that it fails on new data. |
| Sharpe ratio | Return divided by how bumpy the ride was. Higher is better; above 1 is good. |
| Deflated Sharpe | A Sharpe check that allows for luck when many variations were tried. |
| RPC | The address of a blockchain server we ask for data (read-only here). |
| SQLite | A database stored in a single file. Open it with "DB Browser for SQLite" to look inside. |
| `.venv` | A private folder of Python libraries just for this project. |

# Options Signal Board + Paper Trading Bot

One program that does four things:
1. **Dashboard** at http://127.0.0.1:8050 with three tabs: Signals, Paper Trading, and News & AI.
2. **Paper trading bot.** It trades NIFTY options with paper money (₹1,00,000 by default) and keeps a full record.
3. **Telegram alerts and commands.**
4. **News + Gemini AI + an ML model** that assist the decisions.

## Start it
```
python dashboard/app.py
```
Test mode (no Telegram messages, separate records):
```
python dashboard/app.py --test
```
To run it 24/7 for free, see [../deploy/DEPLOY.md](../deploy/DEPLOY.md).

## How the bot trades
**Every closed 5-minute candle** it reads a set of technical indicators (EMA, RSI, MACD, Supertrend, and the
higher-timeframe trends) and, when they line up, arms an order on a break of the last candle. News and
fundamentals can only block a trade, never force one.

**Every second** it manages open positions: entry trigger, stop-loss, a first profit level that locks in gains,
a trailing stop, a target, an opposite-signal exit, and a hard square-off before the close. Sells happen at the
bid, buys at the ask, and brokerage, STT, GST and exchange charges are all deducted.

**Strategy parameters** (entry thresholds, stop and target distances, strike selection, position sizing) are
loaded at runtime from the `STRATEGY_CONFIG` environment variable, so they can be changed without editing code.
The defaults in the source are neutral placeholders.

**Risk rules:** a fixed share of equity risked per trade, a cap on capital per trade, a daily loss limit, a
per-day trade cap, a cooldown after a loss, and no entries late in the session.

## Records (`dashboard/data/`)
- `paper_trading.db` holds every trade, fill, signal, the equity curve and the activity log.
- CSV downloads are on the Paper Trading tab.
- `ml_dataset.csv`, `ml_model.json`, `ml_model.pkl` are the ML model's memory.
- `ai_memory.json` holds Gemini's past calls, fed back so it can learn from its record.

## Telegram
Alerts for start-up, the morning brief, signals, fills, profit booking, exits, the daily report and the weekly
report. Commands: `/status`, `/today`, `/week`, `/signal NIFTY`, `/news`, `/close`, `/condor`, `/help`.

## Settings
Change any of these with an environment variable or a line in `.env`, e.g. `PAPER_CAPITAL=200000`:

| Setting | Default | Meaning |
|---|---|---|
| PAPER_CAPITAL | 100000 | starting paper money (fresh database only) |
| PAPER_SYMBOLS | NIFTY | what to trade |
| PAPER_START | — | when paper trading begins |
| GEMINI_API_KEY | — | turns on Gemini news analysis |
| DASHBOARD_PASSWORD | — | set this when the dashboard is online |
| STRATEGY_CONFIG | — | JSON of the tuned strategy parameters |

## Data sources and limits
- **Candles:** Yahoo Finance. **Live spot & option chain:** NSE. **News:** Google News, Economic Times, Moneycontrol.
- These free sources are near-real-time, not tick-by-tick. True tick data needs a broker API (e.g. Angel One SmartAPI).

⚠ For learning and paper trading only. This is not investment advice.

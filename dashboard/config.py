"""
All settings in one place. Every value can be overridden with an environment
variable (or a line in the project's .env file).
"""
import os
import sys
from pathlib import Path

from dotenv import load_dotenv

import tuning

ROOT = Path(__file__).resolve().parent
load_dotenv(ROOT.parent / ".env")
load_dotenv(ROOT / ".env")


def _env(name, default, cast=str):
    v = os.getenv(name)
    if v is None or v == "":
        return default
    try:
        return cast(v)
    except Exception:
        return default


def _ids():
    raw = os.getenv("CHAT_IDS") or ""
    if not raw:
        # .env may hold several CHAT_ID= lines; python-dotenv keeps only the last,
        # so read the file directly to collect all of them.
        for f in (ROOT.parent / ".env", ROOT / ".env"):
            if f.exists():
                for line in f.read_text(encoding="utf-8").splitlines():
                    if line.strip().startswith("CHAT_ID="):
                        raw += "," + line.split("=", 1)[1].strip()
    return [x.strip() for x in raw.split(",") if x.strip()]


# `python app.py --test` -> separate database and no Telegram messages (for local testing)
TEST_MODE = "--test" in sys.argv

# ── data / storage ──
DATA_DIR = Path(_env("DATA_DIR", str(ROOT / ("data_test" if TEST_MODE else "data"))))
DATA_DIR.mkdir(parents=True, exist_ok=True)
DB_PATH = DATA_DIR / "paper_trading.db"

# ── web ──
PORT = _env("PORT", 8050, int)
HOST = _env("HOST", "127.0.0.1")
DASHBOARD_PASSWORD = _env("DASHBOARD_PASSWORD", "")  # set this when hosting online

# ── telegram ──
BOT_TOKEN = "" if TEST_MODE else _env("BOT_TOKEN", "")
CHAT_IDS = _ids()

# ── paper trading ──
PAPER_ENABLED = _env("PAPER_ENABLED", "1") == "1"
PAPER_CAPITAL = _env("PAPER_CAPITAL", 100000.0, float)          # starting paper money (Rs)
PAPER_SYMBOLS = [s.strip().upper() for s in _env("PAPER_SYMBOLS", "NIFTY").split(",") if s.strip()]  # BANKNIFTY monthly options: too volatility-sensitive
PAPER_START = _env("PAPER_START", "2026-11-30 09:15")           # IST, first day of the test week
PAPER_TF = _env("PAPER_TF", "5m")
RISK_PER_TRADE = _env("RISK_PER_TRADE", 0.02, float)            # 2% of equity at risk per trade
MAX_RISK_PER_TRADE = _env("MAX_RISK_PER_TRADE", 0.05, float)    # hard cap even when ML sizes up (5%)
MAX_CAPITAL_PER_TRADE = _env("MAX_CAPITAL_PER_TRADE", 0.45, float)  # never put >45% of equity in one trade
MAX_RISK_ONE_LOT = _env("MAX_RISK_ONE_LOT", 0.035, float)        # a single lot may risk up to this; above it the trade is skipped
PROTECT_DAY_PROFIT = _env("PROTECT_DAY_PROFIT", "1") == "1"     # after a profit, skip trades that could wipe it out
MAX_TRADES_PER_DAY = _env("MAX_TRADES_PER_DAY", 3, int)    # matches intraday_zoo.py backtest
MAX_OPEN_POSITIONS = _env("MAX_OPEN_POSITIONS", 2, int)
DAILY_LOSS_LIMIT = _env("DAILY_LOSS_LIMIT", 0.04, float)        # stop trading for the day after -4%
MIN_CONFIDENCE = _env("MIN_CONFIDENCE", 50, int)
PENDING_VALID_CANDLES = _env("PENDING_VALID_CANDLES", 3, int)   # entry trigger stays valid this long
COOLDOWN_MIN = _env("COOLDOWN_MIN", 5, int)                    # wait after a losing exit on a symbol
T1_PARTIAL = _env("T1_PARTIAL", "0") == "1"                     # book 50% at T1 (off: backtest showed trailing the full qty earns more)
# ── Weekly iron condor (main strategy since 17-Dec-2026, see condor.py / daily_lab.py) ──
CONDOR_ENABLED = _env("CONDOR_ENABLED", "1") == "1"      # manage an open condor
CONDOR_OPEN_NEW = _env("CONDOR_OPEN_NEW", "0") == "1"    # off since 25-Dec-2026: corrected long-history test ~ break-even
CONDOR_SHORT = _env("CONDOR_SHORT", tuning.condor("short", 300), int)   # short strikes this far from ATM (points)
CONDOR_WING = _env("CONDOR_WING", tuning.condor("wing", 300), int)      # hedge strikes this much further out
CONDOR_SL = _env("CONDOR_SL", tuning.condor("sl", 1.0), float)          # close if loss reaches this x credit
CONDOR_LOTS = _env("CONDOR_LOTS", 1, int)
CONDOR_MIN_CREDIT = _env("CONDOR_MIN_CREDIT", 8.0, float)
CONDOR_CHECK_SEC = _env("CONDOR_CHECK_SEC", 3, int)
FIRST_HOUR_ENABLED = _env("FIRST_HOUR_ENABLED", "1") == "1"   # one-week paper run from 29-Dec-2026 (firsthour.py)
SPREAD_MARGIN = _env("SPREAD_MARGIN", 30000.0, float)         # cash blocked for the sold leg of a spread
INTRADAY_ENABLED = _env("INTRADAY_ENABLED", "0") == "1"   # daily intraday option buying (v3) - user wants daily trades
ML_SIZING = _env("ML_SIZING", "0") == "1"                       # ML lot sizing off: test AUC ~0.50 = no edge
ML_VOTE = _env("ML_VOTE", "0") == "1"                           # ML vote/filter off for the same reason
PREMIUM_LOCK = _env("PREMIUM_LOCK", "0") == "1"                 # option-price lock off: sold on quote blips (trades #6, #7)
ML_MAX_MULT = _env("ML_MAX_MULT", 2, int)                       # cap on the ML lot multiplier (day 1: 3x lost 4.4%)
ML_MIN_PROB = _env("ML_MIN_PROB", 0.47, float)                  # skip trades the ML model dislikes (only when proven)

# ── live feed polling (seconds) ──
SPOT_POLL_SEC = _env("SPOT_POLL_SEC", 2.0, float)
CHAIN_POLL_SEC = _env("CHAIN_POLL_SEC", 8.0, float)
LOOP_SEC = _env("LOOP_SEC", 1.0, float)

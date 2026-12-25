"""
Options Signal Board - data, indicators and signals.

Sources:
  * Yahoo Finance chart API -> OHLC candles (1m..1d) + global market cues
  * NSE public JSON APIs    -> live option chain (ITM premium, IV, OI, PCR),
                               index P/E, P/B, India VIX, FII/DII cash flow
  * yfinance .info          -> stock fundamentals (P/E, ROE, growth, debt)

Educational tool. Not investment advice.
"""
from __future__ import annotations

import math
import threading
import time
from datetime import datetime, timedelta, timezone
from functools import reduce

import numpy as np
import pandas as pd

import config
import tuning
import rules
import requests

IST = timezone(timedelta(hours=5, minutes=30))
UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/120.0 Safari/537.36")

# ─────────────────────────── STRATEGY SETTINGS ───────────────────────────
CFG = {
    "ema_fast": 9,
    "ema_slow": 20,
    "rsi_period": 14,
    "macd_fast": 12, "macd_slow": 26, "macd_signal": 9,
    "atr_period": 14,
    "rr": tuning.cfg("rr", 2.0),               # target = risk x rr
    "itm_depth": tuning.cfg("itm_depth", 1),   # how many strikes in-the-money
    "fresh_bars": 6,         # a cross within N candles counts as "fresh"
    "entry_start": (9, 20),  # no new entries before
    "entry_end": (14, 45),   # no new entries after
    "square_off": (15, 15),  # hard exit time
    "min_tech_votes": tuning.cfg("min_tech_votes", 3.0),   # how aligned the indicators must be
    "counter_votes": tuning.cfg("counter_votes", 3.0),     # alignment needed against the daily trend
    "need_supertrend": True, # Supertrend must point the same way
    "st_period": 10, "st_mult": 3.0,
    "sl_atr": tuning.cfg("sl_atr", 1.5),       # stop-loss distance in ATR
    "trail_atr": tuning.cfg("trail_atr", 1.0), # after T1, trail the stop this many ATR behind the close
    "t1_r": tuning.cfg("t1_r", 1.0),           # T1 at this x risk
    "lock_r": tuning.cfg("lock_r", 0.0),       # at T1 the stop jumps to entry + this x risk
    "extra_setups": tuning.cfg("extra_setups", False),     # run the additional entry setups
    "setup_conf": tuning.cfg("setup_conf", 60),
    "take_r": tuning.cfg("take_r", 0.0),       # smart profit-booking distance (0 = off)
    "take_min": 15,          # minimum minutes held before smart booking
}

TF_MIN = {"1m": 1, "5m": 5, "15m": 15, "30m": 30, "1h": 60}

# name -> (yahoo symbol, NSE chain type, NSE allIndices name, fallback lot)
SYMBOLS = {
    "NIFTY":      ("^NSEI", "Indices", "NIFTY 50", 65),
    "BANKNIFTY":  ("^NSEBANK", "Indices", "NIFTY BANK", 30),
    "FINNIFTY":   ("NIFTY_FIN_SERVICE.NS", "Indices", "NIFTY FINANCIAL SERVICES", 60),
    "MIDCPNIFTY": ("NIFTY_MID_SELECT.NS", "Indices", "NIFTY MIDCAP SELECT", 120),
}


def resolve(symbol: str):
    symbol = symbol.upper().strip()
    if symbol in SYMBOLS:
        y, t, idx, lot = SYMBOLS[symbol]
        return {"name": symbol, "yahoo": y, "type": t, "index_name": idx, "lot": lot, "is_index": True}
    return {"name": symbol, "yahoo": f"{symbol}.NS", "type": "Equity", "index_name": None,
            "lot": None, "is_index": False}


def now_ist():
    return datetime.now(IST)


# ─────────────────────────── CACHE ───────────────────────────
_cache: dict = {}
_cache_lock = threading.Lock()


def cached(key, ttl, fn):
    now = time.time()
    with _cache_lock:
        hit = _cache.get(key)
        if hit and now - hit[0] < ttl:
            return hit[1]
    val = fn()
    with _cache_lock:
        _cache[key] = (now, val)
    return val


# ─────────────────────────── YAHOO ───────────────────────────
_ysess = requests.Session()
_ysess.headers.update({"User-Agent": UA, "Accept": "application/json"})


def yahoo_candles(ysym: str, interval: str, rng: str, ttl: float | None = None) -> pd.DataFrame:
    def _f():
        r = _ysess.get(f"https://query1.finance.yahoo.com/v8/finance/chart/{ysym}",
                       params={"interval": interval, "range": rng, "includePrePost": "false"},
                       timeout=20)
        r.raise_for_status()
        res = r.json()["chart"]["result"][0]
        q = res["indicators"]["quote"][0]
        df = pd.DataFrame({k: q[k] for k in ("open", "high", "low", "close", "volume")},
                          index=pd.to_datetime(res["timestamp"], unit="s", utc=True))
        df.index = df.index.tz_convert(IST).tz_localize(None)
        return df.dropna(subset=["close"])
    if ttl is None:
        ttl = 20 if interval != "1d" else 600
    return cached(("y", ysym, interval, rng), ttl, _f)


def yahoo_quote(ysym: str):
    """Last price + % change vs previous close."""
    def _f():
        r = _ysess.get(f"https://query1.finance.yahoo.com/v8/finance/chart/{ysym}",
                       params={"interval": "1d", "range": "5d"}, timeout=15)
        r.raise_for_status()
        res = r.json()["chart"]["result"][0]
        last = res["meta"].get("regularMarketPrice")
        closes = [c for c in res["indicators"]["quote"][0]["close"] if c]
        prev = closes[-2] if len(closes) >= 2 else res["meta"].get("chartPreviousClose")
        chg = (last - prev) / prev * 100 if last and prev else None
        return {"last": last, "chg": chg}
    try:
        return cached(("yq", ysym), 300, _f)
    except Exception:
        return {"last": None, "chg": None}


# ─────────────────────────── NSE ───────────────────────────
class NSE:
    """NSE needs browser cookies; refresh them every few minutes or on failure."""

    def __init__(self):
        self.s = None
        self.t = 0
        self.lock = threading.Lock()

    def _session(self):
        with self.lock:
            if self.s is None or time.time() - self.t > 240:
                s = requests.Session()
                s.headers.update({"User-Agent": UA, "Accept": "application/json, text/plain, */*",
                                  "Accept-Language": "en-US,en;q=0.9",
                                  "Referer": "https://www.nseindia.com/option-chain"})
                s.get("https://www.nseindia.com/option-chain", timeout=15)
                self.s, self.t = s, time.time()
            return self.s

    def get(self, path, params=None):
        for _ in range(2):
            try:
                r = self._session().get(f"https://www.nseindia.com/api/{path}", params=params, timeout=12)
                if r.status_code == 200:
                    return r.json()
            except Exception:
                pass
            self.s = None  # refresh cookies and retry once
        raise RuntimeError(f"NSE {path} unavailable")


nse = NSE()


def expiries(sym):
    return cached(("exp", sym["name"]), 3600,
                  lambda: nse.get("option-chain-contract-info", {"symbol": sym["name"]})["expiryDates"])


def pick_expiry(sym):
    """Nearest expiry at least 2 days away (day 1: a 1-day-to-expiry option lost value fast)."""
    ex = expiries(sym)
    today = now_ist().date()
    for e in ex:
        if (datetime.strptime(e, "%d-%b-%Y").date() - today).days >= 2:
            return e, ex
    return ex[0], ex


def option_chain(sym, expiry=None, ttl=8):
    def _f():
        chosen, ex = (expiry, expiries(sym)) if expiry else pick_expiry(sym)
        data = nse.get("option-chain-v3", {"type": sym["type"], "symbol": sym["name"], "expiry": chosen})
        return {"expiry": chosen, "expiries": ex[:6], "records": data["records"], "fetched": time.time()}
    return cached(("oc", sym["name"], expiry), ttl, _f)


def all_indices(ttl=60):
    return cached(("allidx",), ttl, lambda: nse.get("allIndices")["data"])


def fii_dii():
    return cached(("fii",), 900, lambda: nse.get("fiidiiTradeReact"))


def holidays():
    """Set of NSE trading-holiday dates (F&O segment)."""
    def _f():
        d = nse.get("holiday-master", {"type": "trading"})
        rows = d.get("FO") or d.get("CM") or []
        return {datetime.strptime(r["tradingDate"], "%d-%b-%Y").date() for r in rows if r.get("tradingDate")}
    try:
        return cached(("hol",), 86400, _f)
    except Exception:
        return set()


def stock_info(ysym):
    def _f():
        import yfinance as yf
        return yf.Ticker(ysym).info
    return cached(("info", ysym), 3600, _f)


# ─────────────────────────── INDICATORS ───────────────────────────
def ema(s, n):
    return s.ewm(span=n, adjust=False).mean()


def rsi(close, n=14):
    d = close.diff()
    up = d.clip(lower=0).ewm(alpha=1 / n, adjust=False).mean()
    dn = (-d.clip(upper=0)).ewm(alpha=1 / n, adjust=False).mean()
    rs = up / dn.replace(0, np.nan)
    return (100 - 100 / (1 + rs)).fillna(50)


def macd(close, f=12, s=26, sig=9):
    line = ema(close, f) - ema(close, s)
    signal = ema(line, sig)
    return line, signal, line - signal


def atr(df, n=14):
    pc = df["close"].shift()
    tr = pd.concat([df["high"] - df["low"], (df["high"] - pc).abs(), (df["low"] - pc).abs()], axis=1).max(axis=1)
    return tr.ewm(alpha=1 / n, adjust=False).mean()


def add_indicators(df):
    df = df.copy()
    df["ema_f"] = ema(df["close"], CFG["ema_fast"])
    df["ema_s"] = ema(df["close"], CFG["ema_slow"])
    df["rsi"] = rsi(df["close"], CFG["rsi_period"])
    df["macd"], df["macd_sig"], df["macd_hist"] = macd(df["close"], CFG["macd_fast"], CFG["macd_slow"], CFG["macd_signal"])
    df["atr"] = atr(df, CFG["atr_period"])
    df["st"] = supertrend(df, CFG["st_period"], CFG["st_mult"])
    return df


def supertrend(df, n=10, mult=3.0):
    """Supertrend direction per candle: +1 up, -1 down."""
    hl2 = (df["high"] + df["low"]) / 2
    pc = df["close"].shift()
    tr = pd.concat([df["high"] - df["low"], (df["high"] - pc).abs(), (df["low"] - pc).abs()], axis=1).max(axis=1)
    a = tr.ewm(alpha=1 / n, adjust=False).mean()
    ub, lb = (hl2 + mult * a).values, (hl2 - mult * a).values
    c = df["close"].values
    fu, fl = ub.copy(), lb.copy()
    dirn = np.ones(len(df))
    for i in range(1, len(df)):
        fu[i] = ub[i] if ub[i] < fu[i - 1] or c[i - 1] > fu[i - 1] else fu[i - 1]
        fl[i] = lb[i] if lb[i] > fl[i - 1] or c[i - 1] < fl[i - 1] else fl[i - 1]
        if dirn[i - 1] == 1:
            dirn[i] = -1 if c[i] < fl[i] else 1
        else:
            dirn[i] = 1 if c[i] > fu[i] else -1
    return pd.Series(dirn, index=df.index)


def closed_candles(df, tf):
    """Drop the candle that is still forming so signals never repaint."""
    if df.empty or tf not in TF_MIN:
        return df
    last_start = pd.Timestamp(df.index[-1])
    now = pd.Timestamp(now_ist().replace(tzinfo=None))
    if now < last_start + timedelta(minutes=TF_MIN[tf]):
        return df.iloc[:-1]
    return df


def last_cross(a: pd.Series, b: pd.Series):
    """Index position + direction of the most recent cross of a over b."""
    diff = np.sign((a - b).values)
    for i in range(len(diff) - 1, 0, -1):
        if diff[i] != diff[i - 1] and diff[i] != 0:
            return i, ("UP" if diff[i] > 0 else "DOWN")
    return None, None


# ─────────────────────────── OPTION MATH ───────────────────────────
def _ncdf(x):
    return 0.5 * (1 + math.erf(x / math.sqrt(2)))


def bs_price_delta(S, K, T, iv, kind, r=0.065):
    T = max(T, 1 / (365 * 24))
    iv = max(iv, 0.05)
    d1 = (math.log(S / K) + (r + iv * iv / 2) * T) / (iv * math.sqrt(T))
    d2 = d1 - iv * math.sqrt(T)
    if kind == "CE":
        return S * _ncdf(d1) - K * math.exp(-r * T) * _ncdf(d2), _ncdf(d1)
    return K * math.exp(-r * T) * _ncdf(-d2) - S * _ncdf(-d1), _ncdf(d1) - 1


def lot_from_chain(rows, fallback):
    """Lot size = GCD of order quantities in the chain (orders are always whole lots)."""
    qty = []
    for row in rows:
        for side in ("CE", "PE"):
            o = row.get(side) or {}
            for k in ("buyQuantity1", "sellQuantity1"):
                v = o.get(k)
                if isinstance(v, (int, float)) and v > 0:
                    qty.append(int(v))
    if len(qty) >= 10:
        g = reduce(math.gcd, qty)
        if g > 1:
            return g
    return fallback


def _years_to(expiry):
    exp = datetime.strptime(expiry, "%d-%b-%Y").replace(hour=15, minute=30, tzinfo=IST)
    return max((exp - now_ist()).total_seconds(), 1800) / (365 * 86400)


def option_quote(chain, strike, kind):
    """Live quote for one contract from a chain snapshot."""
    row = next((r for r in chain["records"]["data"] if r["strikePrice"] == strike), None)
    if not row:
        return None
    o = row.get(kind) or {}
    spot = chain["records"]["underlyingValue"]
    iv = (o.get("impliedVolatility") or 0) / 100 or 0.15
    theo, delta = bs_price_delta(spot, strike, _years_to(chain["expiry"]), iv, kind)
    ltp = o.get("lastPrice") or 0
    bid, ask = o.get("buyPrice1") or 0, o.get("sellPrice1") or 0
    mid = (bid + ask) / 2 if bid and ask else 0
    price = ltp
    if (o.get("totalTradedVolume") or 0) < 50 and mid:  # thin strike: LTP may be stale
        price = mid
    if not price:
        price = theo
    return {"kind": kind, "strike": strike, "expiry": chain["expiry"], "spot": spot,
            "ltp": round(price, 2), "bid": bid or round(price * 0.997, 2), "ask": ask or round(price * 1.003, 2),
            "iv": round(iv * 100, 2), "oi": o.get("openInterest"), "volume": o.get("totalTradedVolume"),
            "delta": round(delta, 3), "theo": round(theo, 2),
            "days_to_expiry": round(_years_to(chain["expiry"]) * 365, 1)}


def pick_option(chain, spot, kind):
    """ITM strike: CE below spot, PE above spot, `itm_depth` strikes from ATM."""
    strikes = sorted({r["strikePrice"] for r in chain["records"]["data"]})
    # strike gap near the money (far OTM strikes can use bigger gaps)
    near = [k for k in strikes if abs(k - spot) < spot * 0.03]
    step = min((b - a for a, b in zip(near, near[1:])), default=50)
    usable = [k for k in strikes if k % step == 0] or strikes
    atm = min(usable, key=lambda k: abs(k - spot))
    i = usable.index(atm)
    d = CFG["itm_depth"]
    i = max(0, i - d) if kind == "CE" else min(len(usable) - 1, i + d)
    return option_quote(chain, usable[i], kind)


# ─────────────────────────── FALLBACK PRICING (NSE unreachable) ───────────────────────────
STRIKE_STEP = {"NIFTY": 50, "BANKNIFTY": 100, "FINNIFTY": 50, "MIDCPNIFTY": 25}
IV_MULT = {"NIFTY": 1.0, "BANKNIFTY": 1.2, "FINNIFTY": 1.1, "MIDCPNIFTY": 1.3}


def yahoo_spot(sym):
    """Near-real-time spot from Yahoo (1-minute chart meta)."""
    def _f():
        r = _ysess.get(f"https://query1.finance.yahoo.com/v8/finance/chart/{sym['yahoo']}",
                       params={"interval": "1m", "range": "1d"}, timeout=10)
        r.raise_for_status()
        return float(r.json()["chart"]["result"][0]["meta"]["regularMarketPrice"])
    return cached(("yspot", sym["yahoo"]), 2, _f)


def india_vix():
    try:
        q = yahoo_quote("^INDIAVIX")
        return (q["last"] or 15.0) / 100
    except Exception:
        return 0.15


def fallback_expiry(sym):
    """Weekly Tuesday for NIFTY, last Tuesday of the month for the rest (never same-day)."""
    today = now_ist().date()
    if sym["name"] == "NIFTY":
        d = today + timedelta(days=(1 - today.weekday()) % 7 or 7)
        if (d - today).days < 2:
            d += timedelta(days=7)
        return d.strftime("%d-%b-%Y")
    for add in range(0, 3):
        y, m = today.year + (today.month - 1 + add) // 12, (today.month - 1 + add) % 12 + 1
        last = (datetime(y + (m == 12), m % 12 + 1, 1) - timedelta(days=1)).date()
        last -= timedelta(days=(last.weekday() - 1) % 7)
        if (last - today).days >= 2:
            return last.strftime("%d-%b-%Y")
    return today.strftime("%d-%b-%Y")


def synthetic_quote(sym, spot, strike, kind, expiry):
    iv = india_vix() * IV_MULT.get(sym["name"], 1.8)
    theo, delta = bs_price_delta(spot, strike, _years_to(expiry), iv, kind)
    theo = max(theo, 0.05)
    return {"kind": kind, "strike": strike, "expiry": expiry, "spot": spot,
            "ltp": round(theo, 2), "bid": round(theo * 0.996, 2), "ask": round(theo * 1.004, 2),
            "iv": round(iv * 100, 2), "oi": None, "volume": None, "delta": round(delta, 3), "theo": round(theo, 2),
            "days_to_expiry": round(_years_to(expiry) * 365, 1), "estimated": True}


def synthetic_option(sym, spot, kind):
    step = STRIKE_STEP.get(sym["name"]) or max(1, round(spot * 0.005 / 5) * 5)
    atm = round(spot / step) * step
    strike = atm - CFG["itm_depth"] * step if kind == "CE" else atm + CFG["itm_depth"] * step
    return synthetic_quote(sym, spot, strike, kind, fallback_expiry(sym))


# ─────────────────────────── TIME HELPERS ───────────────────────────
def is_trading_day(d=None):
    d = d or now_ist().date()
    return d.weekday() < 5 and d not in holidays()


def market_state():
    now = now_ist()
    hm = (now.hour, now.minute)
    if not is_trading_day(now.date()):
        return "CLOSED", "Market closed today (weekend/holiday). Next session opens 9:15 AM."
    if hm < (9, 15):
        return "PRE", "Market not open yet. Opens 9:15 AM; entries allowed after 9:20 AM."
    if hm >= (15, 30):
        return "CLOSED", "Market closed for today. This plan is for the next session - re-check after 9:20 AM."
    if hm < CFG["entry_start"]:
        return "OPEN", "First 5 minutes are volatile - wait until 9:20 AM to enter."
    if hm >= CFG["entry_end"]:
        return "LATE", "No new entries after 2:45 PM. Only manage open trades; exit everything by 3:15 PM."
    return "OPEN", "Entry window is open (9:20 AM - 2:45 PM). Exit everything by 3:15 PM."


def fmt_t(ts):
    return pd.Timestamp(ts).strftime("%d-%b %H:%M")


# ─────────────────────────── TRADE PLAN ───────────────────────────
def trade_plan(df, direction, entry_rule, sl_mode="blend"):
    """Spot-level entry / SL / targets.
    sl_mode: 'ema' beyond slow EMA | 'atr' 1.2 x ATR | 'swing' last 10-candle swing | 'blend' wider of swing & EMA"""
    last = df.iloc[-1]
    a = float(last["atr"])
    swing = df.iloc[-10:]
    slow = float(last["ema_s"])
    if direction == "CALL":
        entry = max(float(last["high"]), float(last["close"])) + 0.1 * a  # break of last candle high
        sl = {"ema": slow - 0.3 * a, "atr": entry - CFG["sl_atr"] * a, "swing": float(swing["low"].min()) - 0.1 * a,
              "blend": min(float(swing["low"].min()), slow - 0.3 * a)}[sl_mode]
        sl = max(min(sl, entry - 0.8 * a), entry - 3 * a)
        risk = entry - sl
        t1, tgt = entry + CFG["t1_r"] * risk, entry + CFG["rr"] * risk
    else:
        entry = min(float(last["low"]), float(last["close"])) - 0.1 * a
        sl = {"ema": slow + 0.3 * a, "atr": entry + CFG["sl_atr"] * a, "swing": float(swing["high"].max()) + 0.1 * a,
              "blend": max(float(swing["high"].max()), slow + 0.3 * a)}[sl_mode]
        sl = min(max(sl, entry + 0.8 * a), entry + 3 * a)
        risk = sl - entry
        t1, tgt = entry - CFG["t1_r"] * risk, entry - CFG["rr"] * risk
    return {"entry": round(entry, 2), "sl": round(sl, 2), "t1": round(t1, 2), "target": round(tgt, 2),
            "risk_pts": round(risk, 2), "entry_rule": entry_rule}


def attach_option(plan, opt, lot, spot):
    """Translate spot levels into option premium levels using delta."""
    if not opt:
        return plan
    d = abs(opt["delta"]) or 0.6
    sgn = 1 if opt["kind"] == "CE" else -1
    pe = max(opt["ltp"] + d * (plan["entry"] - spot) * sgn, 0.05)
    psl = max(pe - d * abs(plan["entry"] - plan["sl"]), 0.05)
    pt1 = pe + d * abs(plan["entry"] - plan["t1"])
    pt = pe + d * abs(plan["entry"] - plan["target"])
    plan["option"] = {
        **opt,
        "symbol": f"{opt['strike']} {opt['kind']}",
        "premium_entry": round(pe, 2), "premium_sl": round(psl, 2),
        "premium_t1": round(pt1, 2), "premium_target": round(pt, 2),
        "lot": lot,
        "capital_per_lot": round(pe * lot, 0),
        "risk_per_lot": round((pe - psl) * lot, 0),
        "reward_per_lot": round((pt - pe) * lot, 0),
    }
    return plan


# ─────────────────────────── INDICATOR SIGNALS ───────────────────────────
def _cross_info(df, i, label):
    if i is None:
        return None
    return {"time": fmt_t(df.index[i]), "price": round(float(df["close"].iloc[i]), 2),
            "dir": label, "bars_ago": len(df) - 1 - i}


def ema_signal(df):
    i, dirn = last_cross(df["ema_f"], df["ema_s"])
    last = df.iloc[-1]
    fast, slow = float(last["ema_f"]), float(last["ema_s"])
    bull = fast > slow
    bars_ago = len(df) - 1 - i if i is not None else None
    fresh = bars_ago is not None and bars_ago <= CFG["fresh_bars"]
    gap_pct = (fast - slow) / slow * 100
    price_ok = (last["close"] > fast) if bull else (last["close"] < fast)
    f, s = CFG["ema_fast"], CFG["ema_slow"]
    notes = []
    if fresh:
        notes.append(f"Fresh cross {bars_ago} candles ago - EMA {f} crossed {'above' if dirn == 'UP' else 'below'} EMA {s}")
    elif i is not None:
        notes.append(f"Last cross was {bars_ago} candles ago - trend still running")
    if not price_ok:
        notes.append(f"Price is on the wrong side of EMA {f} - pullback / weakness, wait for confirmation")
    if abs(gap_pct) < 0.03:
        notes.append("EMAs are very close - sideways market, whipsaw risk")
    strength = ("STRONG" if (fresh or abs(gap_pct) > 0.08) and price_ok
                else "WEAK" if abs(gap_pct) < 0.03 or not price_ok else "MODERATE")
    direction = "CALL" if bull else "PUT"
    return {
        "name": f"EMA {f}/{s} Crossover", "key": "ema",
        "direction": direction, "action": direction if strength != "WEAK" else "WAIT", "strength": strength,
        "values": {f"EMA {f}": round(fast, 2), f"EMA {s}": round(slow, 2), "Gap %": round(gap_pct, 3)},
        "cross": _cross_info(df, i, "Bullish (UP)" if dirn == "UP" else "Bearish (DOWN)"),
        "notes": notes,
        "_entry_rule": "Buy when spot breaks above the last candle high" if bull
                       else "Buy when spot breaks below the last candle low",
    }


def rsi_signal(df):
    r = df["rsi"]
    now, prev3 = float(r.iloc[-1]), float(r.iloc[-4])
    rising = now > prev3
    i, dirn = last_cross(r, pd.Series(50.0, index=r.index))
    notes = []
    if now >= 70:
        notes.append("Overbought (70+) - new CALLs are risky, a pullback can come")
    elif now <= 30:
        notes.append("Oversold (30-) - new PUTs are risky, a bounce can come")
    if now > 50 and rising:
        direction, action, strength = "CALL", "CALL", "STRONG" if now > 60 else "MODERATE"
        notes.append("RSI above 50 and rising - bullish momentum")
    elif now < 50 and not rising:
        direction, action, strength = "PUT", "PUT", "STRONG" if now < 40 else "MODERATE"
        notes.append("RSI below 50 and falling - bearish momentum")
    else:
        direction = "CALL" if now > 50 else "PUT"
        action, strength = "WAIT", "WEAK"
        notes.append("RSI level and direction disagree - weak momentum, wait")
    if (now >= 75 and direction == "CALL") or (now <= 25 and direction == "PUT"):
        action = "WAIT"
    w = df.iloc[-20:]
    if len(w) == 20:
        if w["close"].iloc[-1] >= w["close"].max() * 0.9995 and r.iloc[-1] < r.iloc[-20:].max() - 5:
            notes.append("Warning: bearish divergence (price at high, RSI lower)")
        if w["close"].iloc[-1] <= w["close"].min() * 1.0005 and r.iloc[-1] > r.iloc[-20:].min() + 5:
            notes.append("Warning: bullish divergence (price at low, RSI higher)")
    zone = "Overbought" if now >= 70 else "Oversold" if now <= 30 else "Bullish" if now > 50 else "Bearish"
    return {
        "name": f"RSI ({CFG['rsi_period']})", "key": "rsi",
        "direction": direction, "action": action, "strength": strength,
        "values": {"RSI": round(now, 2), "RSI 3 candles ago": round(prev3, 2), "Zone": zone},
        "cross": _cross_info(df, i, "Crossed above 50" if dirn == "UP" else "Crossed below 50"),
        "notes": notes,
        "_entry_rule": "Buy when spot breaks the last candle high while RSI stays above 50" if direction == "CALL"
                       else "Buy when spot breaks the last candle low while RSI stays below 50",
    }


def macd_signal(df):
    i, dirn = last_cross(df["macd"], df["macd_sig"])
    last = df.iloc[-1]
    m, s, h = float(last["macd"]), float(last["macd_sig"]), float(last["macd_hist"])
    h_prev = float(df["macd_hist"].iloc[-2])
    bull = m > s
    bars_ago = len(df) - 1 - i if i is not None else None
    fresh = bars_ago is not None and bars_ago <= CFG["fresh_bars"]
    expanding = abs(h) > abs(h_prev)
    above_zero = m > 0
    notes = []
    if fresh:
        notes.append(f"Fresh {'bullish' if bull else 'bearish'} cross {bars_ago} candles ago")
    notes.append("Histogram growing (momentum increasing)" if expanding else "Histogram shrinking (momentum slowing)")
    notes.append(f"MACD is {'above' if above_zero else 'below'} the zero line")
    aligned = (bull and above_zero) or (not bull and not above_zero)
    strength = "STRONG" if aligned and expanding else "MODERATE" if fresh or aligned else "WEAK"
    direction = "CALL" if bull else "PUT"
    return {
        "name": f"MACD ({CFG['macd_fast']},{CFG['macd_slow']},{CFG['macd_signal']})", "key": "macd",
        "direction": direction, "action": direction if strength != "WEAK" else "WAIT", "strength": strength,
        "values": {"MACD": round(m, 2), "Signal": round(s, 2), "Histogram": round(h, 2)},
        "cross": _cross_info(df, i, "Bullish (UP)" if dirn == "UP" else "Bearish (DOWN)"),
        "notes": notes,
        "_entry_rule": "Buy when spot breaks the last candle high while MACD stays above signal" if bull
                       else "Buy when spot breaks the last candle low while MACD stays below signal",
    }


def htf_trend(df):
    last = df.iloc[-1]
    if last["ema_f"] > last["ema_s"] and last["close"] > last["ema_s"]:
        return "UP"
    if last["ema_f"] < last["ema_s"] and last["close"] < last["ema_s"]:
        return "DOWN"
    return "SIDEWAYS"


# ─────────────────────────── FUNDAMENTALS ───────────────────────────
GLOBAL = [("S&P 500", "^GSPC", 1), ("Nasdaq", "^IXIC", 1), ("Nikkei", "^N225", 1),
          ("Hang Seng", "^HSI", 1), ("Crude oil (WTI)", "CL=F", -1), ("USD/INR", "INR=X", -1),
          ("US 10Y yield", "^TNX", -1), ("Dollar index", "DX-Y.NYB", -1)]


def _f(x):
    try:
        return float(x)
    except Exception:
        return None


def fundamentals(sym, chain):
    def _build():
        return _fundamentals(sym, chain)
    return cached(("fund", sym["name"]), 120, _build)


def _fundamentals(sym, chain):
    items, score = [], 0

    def add(label, value, verdict, pts, why=""):
        nonlocal score
        score += pts
        items.append({"label": label, "value": value, "verdict": verdict, "pts": pts, "why": why})

    try:
        idx = all_indices()
        vix = next((d for d in idx if d.get("index") == "INDIA VIX"), None)
        if vix:
            v = _f(vix["last"])
            add("India VIX", f"{v:.2f} ({_f(vix['percentChange']):+.2f}%)",
                "High volatility" if v > 20 else "Normal" if v > 12 else "Low",
                -1 if v > 20 else 0,
                "VIX above 20 = expensive premiums, use wider SL and smaller size" if v > 20
                else "OK conditions for buying options")
        if sym["is_index"]:
            row = next((d for d in idx if d.get("index") == sym["index_name"]), None)
            if row:
                pe, pb, dy = _f(row.get("pe")), _f(row.get("pb")), _f(row.get("dy"))
                if pe:
                    add("Index P/E", f"{pe:.2f}", "Cheap" if pe < 19 else "Expensive" if pe > 24 else "Fair",
                        1 if pe < 19 else -1 if pe > 24 else 0, "Compared with the long-term average of ~20-22")
                if pb:
                    add("Index P/B", f"{pb:.2f}", "-", 0, "Price vs book value")
                if dy:
                    add("Dividend yield", f"{dy:.2f}%", "-", 0)
                hi, lo, last = _f(row.get("yearHigh")), _f(row.get("yearLow")), _f(row.get("last"))
                if hi and lo and last and hi > lo:
                    pos = (last - lo) / (hi - lo) * 100
                    add("Position in 52-week range", f"{pos:.0f}%  (L {lo:,.0f} - H {hi:,.0f})",
                        "Near high" if pos > 85 else "Near low" if pos < 15 else "Middle", 0,
                        "Near the high = resistance, near the low = support")
                adv, dec = _f(row.get("advances")), _f(row.get("declines"))
                if adv is not None and dec:
                    ratio = adv / dec
                    add("Advances / Declines", f"{adv:.0f} / {dec:.0f}",
                        "Breadth positive" if ratio > 1.2 else "Breadth negative" if ratio < 0.8 else "Mixed",
                        1 if ratio > 1.2 else -1 if ratio < 0.8 else 0, "How many stocks in the index rose vs fell")
    except Exception as e:
        items.append({"label": "NSE index data", "value": "N/A", "verdict": str(e)[:60], "pts": 0, "why": ""})

    if not sym["is_index"]:
        try:
            info = stock_info(sym["yahoo"])
            pe, fpe = _f(info.get("trailingPE")), _f(info.get("forwardPE"))
            if pe:
                add("P/E (TTM)", f"{pe:.1f}" + (f"  | Forward {fpe:.1f}" if fpe else ""),
                    "Growth expected" if fpe and fpe < pe else "-", 1 if fpe and fpe < pe * 0.9 else 0,
                    "Forward P/E below TTM P/E = earnings expected to grow")
            roe = _f(info.get("returnOnEquity"))
            if roe is not None:
                add("ROE", f"{roe*100:.1f}%", "Good" if roe > 0.15 else "Weak" if roe < 0.08 else "OK",
                    1 if roe > 0.15 else -1 if roe < 0.08 else 0, "15%+ is considered good")
            de = _f(info.get("debtToEquity"))
            if de is not None:
                add("Debt / Equity", f"{de/100:.2f}", "High debt" if de > 150 else "Under control",
                    -1 if de > 150 else 1 if de < 50 else 0)
            for k, lbl in (("revenueGrowth", "Revenue growth (YoY)"), ("earningsGrowth", "Earnings growth (YoY)")):
                g = _f(info.get(k))
                if g is not None:
                    add(lbl, f"{g*100:+.1f}%", "Growing" if g > 0.1 else "Falling" if g < 0 else "Slow",
                        1 if g > 0.1 else -1 if g < 0 else 0)
            pm = _f(info.get("profitMargins"))
            if pm is not None:
                add("Profit margin", f"{pm*100:.1f}%", "-", 0)
            if info.get("sector"):
                add("Sector", info.get("sector"), "-", 0, info.get("industry") or "")
        except Exception as e:
            items.append({"label": "Stock fundamentals", "value": "N/A", "verdict": str(e)[:60], "pts": 0, "why": ""})

    try:
        for row in fii_dii():
            nv = _f(row.get("netValue"))
            cat = row.get("category") or ""
            pts = (1 if nv > 0 else -1) if cat.startswith("FII") and abs(nv) > 500 else 0
            add(f"{cat} net ({row.get('date')})", f"Rs {nv:,.0f} Cr", "Buying" if nv > 0 else "Selling", pts,
                "FII money flow has the biggest effect on index direction" if cat.startswith("FII") else "")
    except Exception:
        pass

    if chain:
        try:
            rows = chain["records"]["data"]
            ce_oi = sum((r.get("CE") or {}).get("openInterest", 0) or 0 for r in rows)
            pe_oi = sum((r.get("PE") or {}).get("openInterest", 0) or 0 for r in rows)
            pcr = pe_oi / ce_oi if ce_oi else 0
            add("PCR (open interest)", f"{pcr:.2f}",
                "Bullish (put writing)" if pcr > 1.2 else "Bearish (call writing)" if pcr < 0.7 else "Neutral",
                1 if pcr > 1.2 else -1 if pcr < 0.7 else 0, f"Expiry {chain['expiry']}")
            mx_ce = max(rows, key=lambda r: (r.get("CE") or {}).get("openInterest", 0) or 0)
            mx_pe = max(rows, key=lambda r: (r.get("PE") or {}).get("openInterest", 0) or 0)
            add("Biggest resistance (max call OI)", f"{mx_ce['strikePrice']}", "-", 0, "Call writers sit here")
            add("Biggest support (max put OI)", f"{mx_pe['strikePrice']}", "-", 0, "Put writers sit here")
            u = chain["records"]["underlyingValue"]
            near = [r["strikePrice"] for r in rows if abs(r["strikePrice"] - u) < u * 0.06]

            def pain(k):
                return sum(max(0, k - r["strikePrice"]) * ((r.get("CE") or {}).get("openInterest", 0) or 0) +
                           max(0, r["strikePrice"] - k) * ((r.get("PE") or {}).get("openInterest", 0) or 0) for r in rows)
            if near:
                add("Max pain", f"{min(near, key=pain)}", "-", 0, "Price can get pulled toward this near expiry")
        except Exception:
            pass

    g = []
    for label, ys, sign in GLOBAL:
        q = yahoo_quote(ys)
        if q["last"] is None:
            continue
        chg = q["chg"] or 0
        g.append({"label": label, "last": round(q["last"], 2), "chg": round(chg, 2),
                  "impact": "Positive" if chg * sign > 0.3 else "Negative" if chg * sign < -0.3 else "Neutral"})
    gscore = sum(1 if x["impact"] == "Positive" else -1 if x["impact"] == "Negative" else 0 for x in g)
    if g:
        add("Global cues (total)", f"{gscore:+d}", "Positive" if gscore >= 2 else "Negative" if gscore <= -2 else "Mixed",
            1 if gscore >= 2 else -1 if gscore <= -2 else 0, "US/Asia markets, crude, dollar, bond yields")

    bias = "BULLISH" if score >= 2 else "BEARISH" if score <= -2 else "NEUTRAL"
    return {"items": items, "global": g, "score": score, "bias": bias}


# ─────────────────────────── MAIN ANALYSIS ───────────────────────────
def timing(action, df, state, tf):
    last_t = pd.Timestamp(df.index[-1])
    valid_till = last_t + timedelta(minutes=TF_MIN.get(tf, 5) * (1 + 3))
    if action in ("WAIT", "NO TRADE"):
        when = "Do not enter now - wait for the setup to confirm"
    elif state == "OPEN":
        when = f"Now until {valid_till.strftime('%H:%M')} - only if the trigger price breaks"
    elif state == "LATE":
        when = "No new entries today (after 2:45 PM)"
    else:
        when = "Next session after 9:20 AM - re-check that the signal is still valid first"
    sq = CFG["square_off"]
    return {
        "signal_candle": fmt_t(last_t),
        "enter": when,
        "exit": f"At T1 ({CFG['t1_r']:g}R) lock profit: stop to entry + {CFG['lock_r']:g}R, then trail it "
                f"{CFG['trail_atr']:g} x ATR behind price. Target {CFG['rr']:g}R. "
                + (f"Book the whole trade if profit is {CFG['take_r']:g}R+ after {CFG['take_min']} min. " if CFG['take_r'] > 0 else "")
                + "Exit on a confirmed opposite signal. "
                f"Always square off by {sq[0]}:{sq[1]:02d}.",
    }


def news_block_reason(side, news):
    """News 'block' is side-aware: strongly bearish news stops CALLs only, strongly bullish stops PUTs only.
    A full stop is kept only when the direction is unclear (e.g. minutes before an RBI decision)."""
    n = news or {}
    if not n.get("block_new_trades"):
        return None
    score = n.get("score", 0) or 0
    if score <= -0.5:
        return "news risk block (bearish - CALLs only)" if side == "CALL" else None
    if score >= 0.5:
        return "news risk block (bullish - PUTs only)" if side == "PUT" else None
    return "news risk block (event risk, direction unclear)"


def extra_setups(df, t_htf):
    """Two extra entry setups that passed the intraday_zoo.py test (70%+ wins on old AND new days, realistic prices).
    Checked on the last closed 5-min candle. Returns (side, name) or (None, None)."""
    if len(df) < 90:
        return None, None
    c, o, h, l = df["close"], df["open"], df["high"], df["low"]
    bw, bq, bstd, blb = (tuning.setup("bb_window", 20), tuning.setup("bb_squeeze_q", 0.2),
                         tuning.setup("bb_std", 2.0), tuning.setup("bb_lookback", 60))
    m20, sd = c.rolling(bw).mean(), c.rolling(bw).std()
    width = 4 * sd / m20
    squeezed = bool(width.iloc[-2] <= width.iloc[-blb - 1:-1].quantile(bq))
    if squeezed and c.iloc[-1] > m20.iloc[-1] + bstd * sd.iloc[-1]:
        return "CALL", "Bollinger squeeze breakout"
    if squeezed and c.iloc[-1] < m20.iloc[-1] - bstd * sd.iloc[-1]:
        return "PUT", "Bollinger squeeze breakdown"
    # VWAP pullback (time-weighted average price of today; the index has no volume) in the 15-min trend direction
    today = df[df.index.normalize() == df.index[-1].normalize()]
    tp = (today["high"] + today["low"] + today["close"]) / 3
    vw = float(tp.mean())
    lc, lo_, lh, ll = float(c.iloc[-1]), float(o.iloc[-1]), float(h.iloc[-1]), float(l.iloc[-1])
    if t_htf == "UP" and lc > vw and ll <= vw and lc > lo_:
        return "CALL", "VWAP pullback (bounce in uptrend)"
    if t_htf == "DOWN" and lc < vw and lh >= vw and lc < lo_:
        return "PUT", "VWAP pullback (rejection in downtrend)"
    return None, None


def analyze(symbol="NIFTY", tf="5m", with_fundamentals=True, with_chart=True, news=None):
    sym = resolve(symbol)
    rng = {"1m": "5d", "5m": "5d", "15m": "1mo", "30m": "1mo", "1h": "3mo"}.get(tf, "5d")
    df = add_indicators(closed_candles(yahoo_candles(sym["yahoo"], tf, rng), tf))
    if len(df) < 60:
        raise RuntimeError("Not enough candle data")
    htf_tf = {"1m": "5m", "5m": "15m", "15m": "1h", "30m": "1h", "1h": "1d"}.get(tf, "15m")
    htf = add_indicators(closed_candles(yahoo_candles(sym["yahoo"], htf_tf, "1mo" if htf_tf != "1d" else "1y", ttl=120), htf_tf))
    daily = add_indicators(yahoo_candles(sym["yahoo"], "1d", "1y"))

    chain, chain_err = None, None
    try:
        chain = option_chain(sym)
    except Exception as e:
        chain_err = str(e)

    spot_live = chain["records"]["underlyingValue"] if chain else None
    spot_src = "NSE live"
    if not spot_live:
        try:
            spot_live, spot_src = yahoo_spot(sym), "Yahoo (NSE unreachable)"
        except Exception:
            spot_src = "last candle"
    spot = float(spot_live or df["close"].iloc[-1])
    lot = lot_from_chain(chain["records"]["data"], sym["lot"]) if chain else sym["lot"]

    opts = {}
    for k in ("CE", "PE"):
        try:
            opts[k] = pick_option(chain, spot, k) if chain else synthetic_option(sym, spot, k)
        except Exception:
            opts[k] = None

    state, state_msg = market_state()

    signals = []
    sl_basis = {"ema": f"SL beyond EMA {CFG['ema_slow']}", "atr": "SL = 1.2 x ATR", "swing": "SL beyond last 10-candle swing"}
    for fn, mode in ((ema_signal, "ema"), (rsi_signal, "atr"), (macd_signal, "swing")):
        sg = fn(df)
        plan = trade_plan(df, sg["direction"], sg.pop("_entry_rule"), mode)
        plan["sl_basis"] = sl_basis[mode]
        attach_option(plan, opts.get("CE" if sg["direction"] == "CALL" else "PE"), lot, spot)
        sg["plan"] = plan
        sg["timing"] = timing(sg["action"], df, state, tf)
        signals.append(sg)

    st_dir = "CALL" if df["st"].iloc[-1] > 0 else "PUT"
    st_flip = int((df["st"] != df["st"].shift()).iloc[::-1].values.argmax()) if (df["st"] != df["st"].shift()).any() else None
    st_sig = {
        "name": f"Supertrend ({CFG['st_period']},{CFG['st_mult']:g})", "key": "st",
        "direction": st_dir, "action": st_dir, "strength": "STRONG",
        "values": {"Trend": "Up" if st_dir == "CALL" else "Down"},
        "cross": {"time": fmt_t(df.index[-1 - st_flip]), "price": round(float(df["close"].iloc[-1 - st_flip]), 2),
                  "dir": "Flipped up" if st_dir == "CALL" else "Flipped down", "bars_ago": st_flip} if st_flip is not None else None,
        "notes": ["Used as a filter: the bot only trades in the Supertrend direction (backtest: cut losses a lot)"],
    }
    plan = trade_plan(df, st_dir, "Buy when spot breaks the last candle " + ("high" if st_dir == "CALL" else "low"), "atr")
    plan["sl_basis"] = f"SL = {CFG['sl_atr']} x ATR"
    attach_option(plan, opts.get("CE" if st_dir == "CALL" else "PE"), lot, spot)
    st_sig["plan"] = plan
    st_sig["timing"] = timing(st_dir, df, state, tf)

    fund = fundamentals(sym, chain) if with_fundamentals else {"items": [], "global": [], "score": 0, "bias": "NEUTRAL"}

    # combined vote
    votes = {"CALL": 0.0, "PUT": 0.0}
    weight = {"STRONG": 1.0, "MODERATE": 0.6, "WEAK": 0.2}
    for sg in signals:
        votes[sg["direction"]] += weight[sg["strength"]]
    t_htf, t_daily = htf_trend(htf), htf_trend(daily)
    for t, wt in ((t_htf, 0.8), (t_daily, 0.6)):
        if t == "UP":
            votes["CALL"] += wt
        elif t == "DOWN":
            votes["PUT"] += wt
    tech_votes = dict(votes)   # technical-only votes (what the backtest measured)
    nd_votes = dict(votes)     # same, without the daily trend (for counter-trend trades)
    if t_daily == "UP":
        nd_votes["CALL"] -= 0.6
    elif t_daily == "DOWN":
        nd_votes["PUT"] -= 0.6
    if fund["bias"] == "BULLISH":
        votes["CALL"] += 0.6
    elif fund["bias"] == "BEARISH":
        votes["PUT"] += 0.6
    news_score = (news or {}).get("score", 0) or 0
    if news_score >= 0.25:
        votes["CALL"] += 0.6 * min(1.0, news_score * 2)
    elif news_score <= -0.25:
        votes["PUT"] += 0.6 * min(1.0, -news_score * 2)
    side = "CALL" if votes["CALL"] >= votes["PUT"] else "PUT"
    # ML model: probability that this side reaches T1 before SL (used only if it proved an edge)
    ml_prob, ml_on = None, False
    try:
        import ml
        ml_prob = ml.predict(df, side)
        m = ml.load()
        ml_on = bool(m and m.get("enabled")) and ml_prob is not None and config.ML_VOTE
    except Exception:
        pass
    if ml_on:
        votes[side] += 0.6 * max(-1.0, min(1.0, (ml_prob - 0.5) / 0.1))
    max_votes = 3 * 1.0 + 0.8 + 0.6 + 0.6 + 0.6 + (0.6 if ml_on else 0)
    side = "CALL" if votes["CALL"] >= votes["PUT"] else "PUT"
    conf = round(votes[side] / max_votes * 100)
    agree = sum(1 for s in signals if s["action"] == side)
    # counter-trend: allowed only when the 3 indicators + 15m trend are almost fully aligned
    counter = False
    if tech_votes[side] < CFG["min_tech_votes"]:
        s2 = "CALL" if nd_votes["CALL"] >= nd_votes["PUT"] else "PUT"
        if nd_votes[s2] >= CFG["counter_votes"]:
            counter = True
            if s2 != side:
                side = s2
                try:
                    ml_prob = ml.predict(df, side)
                except Exception:
                    pass
            conf = round(votes[side] / max_votes * 100)
            agree = sum(1 for s in signals if s["action"] == side)
    # ── decision (rules proven in backtest.py) ──
    blockers = []
    if tech_votes[side] < CFG["min_tech_votes"] and not counter:
        blockers.append(f"technical alignment {tech_votes[side]:.2f}/{CFG['min_tech_votes']} needed")
    if agree < 2:
        blockers.append(f"only {agree}/3 indicators agree")
    if CFG["need_supertrend"] and st_dir != side:
        blockers.append("Supertrend points the other way")
    if state == "LATE":
        blockers.append("after 2:45 PM")
    nb = news_block_reason(side, news)
    if nb:
        blockers.append(nb)
    # strong news / fundamentals against the trade = veto (they only ever block, never force a trade)
    if (side == "CALL" and news_score <= -0.5) or (side == "PUT" and news_score >= 0.5):
        blockers.append("news strongly against this side")
    if (side == "CALL" and fund["score"] <= -3) or (side == "PUT" and fund["score"] >= 3):
        blockers.append("fundamentals strongly against this side")
    # The traded rule is rules.signal_frame() - the same function the backtest runs. The cards above are information.
    core_ok, core_ts = None, None
    if tf == "5m":
        full = add_indicators(closed_candles(yahoo_candles(sym["yahoo"], "5m", "60d"), tf))
        core = rules.signal_frame(full, CFG["fresh_bars"]).iloc[-1]
        core_ok, core_ts = bool(core["ok"]), full.index[-1]
        blockers = []
        if core_ok:
            side = "CALL" if core["side"] > 0 else "PUT"
            conf, agree = round(float(core["conf"])), int(core["agree"])
            df = full                                  # stop and trigger distances from the same candles
        else:
            blockers.append(f"no full alignment (score {core['conf']:.0f}, {int(core['agree'])}/3 indicators)")
        if state == "LATE":
            blockers.append("after 2:45 PM")
        nb = news_block_reason(side, news)             # only when a scheduled / breaking event is flagged
        if nb:
            blockers.append(nb)
    action = side if not blockers else "NO TRADE"
    setup = "full alignment" if action != "NO TRADE" else None
    if core_ok is None and action == "NO TRADE" and state != "LATE" and CFG.get("extra_setups", True):
        x_side, x_name = extra_setups(df, t_htf)
        nb = news_block_reason(x_side, news) if x_side else None
        against = x_side and ((x_side == "CALL" and news_score <= -0.5) or (x_side == "PUT" and news_score >= 0.5))
        if x_side and not nb and not against:
            side, action, setup = x_side, x_side, x_name
            agree = sum(1 for s in signals if s["action"] == side)
            conf = max(conf, CFG.get("setup_conf", 70))
            blockers = []
    final_plan = trade_plan(df, side, f"{agree}/3 indicators + trends + Supertrend agree - buy when spot breaks the last candle "
                                      f"{'high' if side == 'CALL' else 'low'}", "atr")
    final_plan["sl_basis"] = f"SL = {CFG['sl_atr']} x ATR, trail {CFG['trail_atr']} x ATR after T1"
    attach_option(final_plan, opts.get("CE" if side == "CALL" else "PE"), lot, spot)
    reasons = [f"{s['name']}: {s['action']} ({s['strength']})" for s in signals]
    reasons.append(f"Supertrend: {st_dir}")
    if counter:
        reasons.append(f"Counter-trend {side}: against the daily trend, allowed because indicators + 15m score "
                       f"{nd_votes[side]:.2f}/{CFG['counter_votes']} needed")
    signals.append(st_sig)
    reasons += [f"{htf_tf} trend: {t_htf}", f"Daily trend: {t_daily}",
                f"Fundamental bias: {fund['bias']} (score {fund['score']:+d})",
                f"News bias: {(news or {}).get('bias', 'N/A')} (score {news_score:+.2f})",
                "ML win chance: " + (f"{ml_prob*100:.0f}%" if ml_prob is not None else "n/a")
                + (f" -> lot size: {ml.size_mult(ml_prob)[1]}" if ml_prob is not None else "")]
    if setup:
        reasons.append(f"Entry setup: {setup}")
    if blockers:
        reasons.append("Why no trade: " + "; ".join(blockers))

    out = {
        "symbol": sym["name"], "tf": tf, "htf_tf": htf_tf,
        "generated_at": now_ist().strftime("%d-%b-%Y %H:%M:%S IST"),
        "last_candle": fmt_t(df.index[-1]), "last_candle_ts": str(df.index[-1]),
        "spot": round(spot, 2), "spot_source": spot_src,
        "prices_estimated": chain is None,
        "day_change": round((spot / float(daily["close"].iloc[-2]) - 1) * 100, 2) if len(daily) > 1 else None,
        "lot": lot, "atr": round(float(df["atr"].iloc[-1]), 2), "last_close": round(float(df["close"].iloc[-1]), 2),
        "market": {"state": state, "msg": state_msg},
        "chain": {"expiry": chain["expiry"], "expiries": chain["expiries"],
                  "time": chain["records"].get("timestamp")} if chain else None,
        "chain_error": chain_err,
        "options": opts,
        "signals": signals,
        "verdict": {"action": action, "side": side, "confidence": conf, "agree": agree, "setup": setup, "rule_candle": str(core_ts) if core_ts is not None else None,
                    "ml_prob": round(ml_prob, 3) if ml_prob is not None else None, "ml_on": ml_on,
                    "votes": {k: round(v, 2) for k, v in votes.items()},
                    "htf_trend": t_htf, "daily_trend": t_daily, "reasons": reasons, "plan": final_plan,
                    "tech_votes": {k: round(v, 2) for k, v in tech_votes.items()}, "blockers": blockers, "counter_trend": counter,
                    "supertrend": st_dir,
                    "timing": timing(action, df, state, tf)},
        "fundamental": fund,
        "news": news,
        "config": dict(CFG),
    }
    if with_chart:
        c = df.iloc[-150:]
        out["chart"] = {
            "t": [int(pd.Timestamp(i).replace(tzinfo=timezone.utc).timestamp()) for i in c.index],
            "o": c["open"].round(2).tolist(), "h": c["high"].round(2).tolist(),
            "l": c["low"].round(2).tolist(), "c": c["close"].round(2).tolist(),
            "ema_f": c["ema_f"].round(2).tolist(), "ema_s": c["ema_s"].round(2).tolist(),
            "rsi": c["rsi"].round(2).tolist(), "macd": c["macd"].round(2).tolist(),
            "macd_sig": c["macd_sig"].round(2).tolist(), "macd_hist": c["macd_hist"].round(2).tolist(),
        }
    return out

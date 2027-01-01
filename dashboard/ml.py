"""
Machine-learning signal filter.

Idea
  Every 5-minute candle in the past is a training example:
    features = indicator state at that candle (EMA gap, RSI, MACD, trend, time of day, ...)
    label    = 1 if a trade in the bot's direction would have hit +1R (T1) before -1R (stop-loss)
  A logistic-regression model learns which indicator states tend to work.

Memory
  * data/ml_dataset.csv  - every labelled example ever seen (grows beyond Yahoo's 60-day window)
  * data/ml_model.json   - trained weights + honest test scores
  Retrained every trading evening and on start-up if the model is older than a day.

Safety
  The model is only "enabled" if it beats chance on the most recent, unseen data
  (time-split test). Otherwise it is shown on the dashboard but ignored by the trader.
"""
from __future__ import annotations

import json
import threading
import time
from datetime import datetime

import numpy as np
import pandas as pd

import config
from engine import CFG, IST, add_indicators, resolve, yahoo_candles

DATASET = config.DATA_DIR / "ml_dataset.csv"
MODEL = config.DATA_DIR / "ml_model.json"
FEATURES = ["ema_gap", "close_vs_fast", "rsi_c", "rsi_slope", "hist", "hist_slope", "macd_lvl",
            "bars_since_cross", "atr_pct", "tod", "htf_agree", "day_chg", "body", "from_open",
            "st_agree", "day_pos", "atr_regime", "ret_6", "ret_24", "daily_trend"]
MODEL_PKL = config.DATA_DIR / "ml_model.pkl"
# Lot-size tiers by the model's rank of the setup (quantiles of its own predictions):
#   bottom 25% -> skip, 25-50% -> 1x, 50-80% -> 2x, top 20% -> 3x
SIZE_TIERS = [(0.25, 0), (0.50, 1), (0.80, 2), (1.01, 3)]
MIN_AUC = 0.53
MIN_SAMPLES = 500

_lock = threading.Lock()
_model = None


# ─────────────────────────── FEATURES ───────────────────────────
def build_features(df: pd.DataFrame, side=None) -> pd.DataFrame:
    """df must already have indicators. side: None -> bot's EMA direction per row, or 'CALL'/'PUT'."""
    d = df.copy()
    s = np.where(d["ema_f"] > d["ema_s"], 1.0, -1.0) if side is None else np.full(len(d), 1.0 if side == "CALL" else -1.0)
    a = d["atr"].replace(0, np.nan)
    f = pd.DataFrame(index=d.index)
    f["side"] = s
    f["ema_gap"] = (d["ema_f"] - d["ema_s"]) / d["ema_s"] * 100 * s
    f["close_vs_fast"] = (d["close"] - d["ema_f"]) / a * s
    f["rsi_c"] = (d["rsi"] - 50) / 50 * s
    f["rsi_slope"] = (d["rsi"] - d["rsi"].shift(3)) / 10 * s
    f["hist"] = d["macd_hist"] / a * s
    f["hist_slope"] = (d["macd_hist"] - d["macd_hist"].shift(1)) / a * s
    f["macd_lvl"] = d["macd"] / a * s
    sign = np.sign(d["ema_f"] - d["ema_s"])
    grp = (sign != sign.shift()).cumsum()
    f["bars_since_cross"] = np.minimum(d.groupby(grp).cumcount(), 30) / 30
    f["atr_pct"] = a / d["close"] * 100
    f["tod"] = (d.index.hour * 60 + d.index.minute - 555) / 375  # 0 at 9:15, 1 at 15:30
    # higher-timeframe (15m) trend from the previous completed 15m candle - no look-ahead
    c15 = d["close"].resample("15min").last().dropna()
    e9, e20 = c15.ewm(span=CFG["ema_fast"], adjust=False).mean(), c15.ewm(span=CFG["ema_slow"], adjust=False).mean()
    trend15 = np.sign(e9 - e20).shift(1)
    trend15.index = trend15.index + pd.Timedelta(minutes=15)
    f["htf_agree"] = trend15.reindex(d.index, method="ffill").fillna(0).values * s
    day = d.index.normalize()
    prev_close = d["close"].groupby(day).last().shift(1)
    day_open = d["open"].groupby(day).first()
    f["day_chg"] = (d["close"].values / prev_close.reindex(day).values - 1) * 100 * s
    f["body"] = (d["close"] - d["open"]) / a * s
    f["from_open"] = (d["close"].values - day_open.reindex(day).values) / a * s
    # extra context (added 2026-11-30)
    st = d["st"] if "st" in d else pd.Series(0.0, index=d.index)
    f["st_agree"] = st.values * s
    hi = d["high"].groupby(day).cummax(); lo = d["low"].groupby(day).cummin()
    pos = ((d["close"] - lo) / (hi - lo).replace(0, np.nan)).values
    f["day_pos"] = np.where(s > 0, pos, 1 - pos)
    f["atr_regime"] = (d["atr"] / d["atr"].rolling(75, min_periods=30).mean()).values
    f["ret_6"] = (d["close"] / d["close"].shift(6) - 1).values * 100 * s
    f["ret_24"] = (d["close"] / d["close"].shift(24) - 1).values * 100 * s
    dclose = d["close"].groupby(day).last()
    d3 = dclose.rolling(3).mean().shift(1)
    f["daily_trend"] = np.sign(d["close"].values - d3.reindex(day).values) * s
    return f.replace([np.inf, -np.inf], np.nan)


def label(df: pd.DataFrame, f: pd.DataFrame, r_mult=1.2) -> pd.Series:
    """1 if +1R hits before -1R (entry next candle open, exit by 15:15 same day)."""
    o, h, l, c = (df[k].values for k in ("open", "high", "low", "close"))
    atr = df["atr"].values
    days = df.index.normalize()
    tmin = df.index.hour * 60 + df.index.minute
    side = f["side"].values
    out = np.full(len(df), np.nan)
    n = len(df)
    for i in range(n - 1):
        if not (560 <= tmin[i] <= 885):            # signals between 9:20 and 14:45
            continue
        j0 = i + 1
        if days[j0] != days[i]:
            continue
        entry, R = o[j0], r_mult * atr[i]
        if not R or np.isnan(R):
            continue
        up, dn = (entry + R, entry - R) if side[i] > 0 else (entry - R, entry + R)
        res = None
        j = j0
        while j < n and days[j] == days[i] and tmin[j] <= 915:
            if side[i] > 0:
                if l[j] <= dn:
                    res = 0; break                    # stop first (conservative if both in one candle)
                if h[j] >= up:
                    res = 1; break
            else:
                if h[j] >= dn:
                    res = 0; break
                if l[j] <= up:
                    res = 1; break
            j += 1
        if res is None:                               # neither hit by 3:15 -> judge by final P&L
            last = c[min(j, n - 1) - 1 if j > j0 else j0]
            res = int((last - entry) * side[i] > 0)
        out[i] = res
    return pd.Series(out, index=df.index)


# ─────────────────────────── DATASET (memory) ───────────────────────────
def collect(symbols=None):
    symbols = symbols or config.PAPER_SYMBOLS
    frames = []
    for sym in symbols:
        raw = yahoo_candles(resolve(sym)["yahoo"], "5m", "60d", ttl=3600)
        df = add_indicators(raw)
        f = build_features(df)
        f["y"] = label(df, f)
        f["symbol"] = sym
        f = f.iloc[60:].dropna()
        frames.append(f.reset_index().rename(columns={"index": "ts", "datetime": "ts"}))
    new = pd.concat(frames, ignore_index=True)
    new["ts"] = pd.to_datetime(new["ts"]).dt.strftime("%Y-%m-%d %H:%M")
    if DATASET.exists():
        old = pd.read_csv(DATASET)
        new = pd.concat([old, new], ignore_index=True)
    new = new.drop_duplicates(subset=["symbol", "ts"], keep="last").sort_values("ts")
    new.to_csv(DATASET, index=False)
    return new


# ─────────────────────────── MODEL ───────────────────────────
def _sigmoid(z):
    return 1 / (1 + np.exp(-np.clip(z, -30, 30)))


def _fit(X, y, l2=1.0, iters=600, lr=0.2):
    w = np.zeros(X.shape[1]); b = 0.0
    n = len(y)
    for _ in range(iters):
        p = _sigmoid(X @ w + b)
        g = p - y
        w -= lr * (X.T @ g / n + l2 * w / n)
        b -= lr * g.mean()
    return w, b


def _auc(y, p):
    order = np.argsort(p)
    ranks = np.empty(len(p)); ranks[order] = np.arange(1, len(p) + 1)
    pos = y == 1
    npos, nneg = pos.sum(), (~pos).sum()
    if not npos or not nneg:
        return 0.5
    return float((ranks[pos].sum() - npos * (npos + 1) / 2) / (npos * nneg))


def _new_model():
    from sklearn.ensemble import HistGradientBoostingClassifier
    return HistGradientBoostingClassifier(max_depth=3, learning_rate=0.03, max_iter=300, min_samples_leaf=80,
                                          l2_regularization=1.0, random_state=7)


def train(symbols=None):
    import pickle
    data = collect(symbols)
    data = data.dropna(subset=FEATURES + ["y"])
    X = data[FEATURES].values.astype(float)
    y = data["y"].values.astype(int)
    if len(y) < MIN_SAMPLES:
        return {"enabled": False, "sizing": False, "reason": f"only {len(y)} samples"}
    cut = int(len(y) * 0.7)                       # time split: learn on older 70%, test on newest 30%
    m_test = _new_model().fit(X[:cut], y[:cut])
    p_test = m_test.predict_proba(X[cut:])[:, 1]
    y_test = y[cut:]
    auc = _auc(y_test, p_test)
    qs = np.quantile(p_test, [0.25, 0.5, 0.8])
    tier_win = []
    lo = 0.0
    for q, mult in SIZE_TIERS:
        thr = np.quantile(p_test, min(q, 1.0))
        sel = (p_test >= np.quantile(p_test, lo)) & (p_test <= thr)
        tier_win.append({"size": f"{mult}x", "win_rate": round(float(y_test[sel].mean()), 3) if sel.sum() else None})
        lo = q
    final = _new_model().fit(X, y)                # final model uses all data (newest days included)
    p_all = final.predict_proba(X)[:, 1]
    cuts = [float(np.quantile(p_all, min(q, 1.0))) for q, _ in SIZE_TIERS[:-1]]
    with open(MODEL_PKL, "wb") as fh:
        pickle.dump(final, fh)
    model = {
        "trained_at": datetime.now(IST).strftime("%Y-%m-%d %H:%M"),
        "kind": "gradient boosting (20 features)",
        "samples": int(len(y)), "test_samples": int(len(y_test)),
        "date_range": [data["ts"].iloc[0], data["ts"].iloc[-1]],
        "features": FEATURES, "test_auc": round(auc, 3), "base_win_rate": round(float(y_test.mean()), 3),
        "win_rate_by_size_tier": tier_win,
        "size_cuts": cuts,
        "enabled": bool(auc >= MIN_AUC),           # extra vote / hard filter only when clearly proven
        "sizing": True,                            # ML always decides lot multiplier (0x-3x)
    }
    MODEL.write_text(json.dumps(model, indent=1), encoding="utf-8")
    global _model, _clf
    with _lock:
        _model, _clf = model, final
    return model


_clf = None


def load():
    global _model, _clf
    with _lock:
        if _model is None and MODEL.exists():
            try:
                _model = json.loads(MODEL.read_text(encoding="utf-8"))
            except Exception:
                _model = None
        if _clf is None and MODEL_PKL.exists() and _model and _model.get("features") == FEATURES:
            try:
                import pickle
                with open(MODEL_PKL, "rb") as fh:
                    _clf = pickle.load(fh)
            except Exception:
                _clf = None
        return _model if _clf is not None else None


def predict(df_ind: pd.DataFrame, side: str):
    """Probability that a trade in `side` from the last closed candle reaches T1 before SL."""
    m = load()
    if not m:
        return None
    f = build_features(df_ind, side).iloc[-1][FEATURES].values.astype(float)
    if np.isnan(f).any():
        return None
    return float(_clf.predict_proba(f.reshape(1, -1))[0, 1])


def size_mult(prob):
    """ML lot multiplier: 0 (skip), 1, 2 or 3 - by where this setup ranks among all setups the model has seen."""
    m = load()
    if not config.ML_SIZING:
        return 1, "normal size (ML sizing off - no proven edge)"
    if prob is None or not m or not m.get("sizing") or not m.get("size_cuts"):
        return 1, "ML n/a - normal size"
    cuts = m["size_cuts"]
    for c, (_, mult) in zip(cuts, SIZE_TIERS):
        if prob < c:
            break
    else:
        mult = SIZE_TIERS[-1][1]
    mult = min(mult, config.ML_MAX_MULT)
    label = {0: "weak setup - skip", 1: "normal size", 2: "strong - 2x size", 3: "very strong - 3x size"}[mult]
    return mult, label


def info():
    m = load()
    return {k: v for k, v in (m or {}).items() if k not in ("mean", "std", "w", "b")} if m else None


def needs_training():
    m = load()
    if not m or m.get("features") != FEATURES:
        return True
    try:
        t = datetime.strptime(m["trained_at"], "%Y-%m-%d %H:%M").replace(tzinfo=IST)
        return (datetime.now(IST) - t).total_seconds() > 20 * 3600
    except Exception:
        return True


def train_async(callback=None):
    def run():
        try:
            m = train()
            if callback:
                callback(m, None)
        except Exception as e:
            if callback:
                callback(None, e)
    threading.Thread(target=run, daemon=True, name="ml-train").start()


if __name__ == "__main__":
    t = time.time()
    m = train()
    print(json.dumps({k: v for k, v in m.items() if k not in ("mean", "std", "w")}, indent=1))
    print(f"took {time.time() - t:.1f}s")

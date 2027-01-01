"""
The entry rule, in ONE place: the live bot and the backtest both call signal_frame(), so what is traded is what was
tested. (Until 25-Dec-2026 the live bot had its own trend definitions, which disagreed with the tested ones.)

Input: 5-minute candles of about 60 days with indicators already added (engine.add_indicators). Only closed candles.
Output per candle: side (+1 CALL / -1 PUT), conf (0-100), agree (0-3), ok (True = entry signal).
"""
import numpy as np
import pandas as pd

import tuning

MAX_VOTES = 6.6


def add_trends(df):
    """15-minute and daily trend columns, using completed candles only."""
    df = df.copy()
    day = df.index.normalize()
    c15 = df["close"].resample("15min").last().dropna()
    t15 = np.sign(c15.ewm(span=9, adjust=False).mean() - c15.ewm(span=20, adjust=False).mean()).shift(1)
    t15.index = t15.index + pd.Timedelta(minutes=15)
    df["t15"] = t15.reindex(df.index, method="ffill").fillna(0).values
    dc = df["close"].groupby(day).last()
    df["tday"] = np.sign(dc - dc.ewm(span=20, adjust=False).mean()).shift(1).reindex(day).fillna(0).values
    return df


def _bars_since_flip(sign):
    return sign.groupby((sign != sign.shift()).cumsum()).cumcount()


def signal_frame(df, fresh_bars=6):
    df = add_trends(df)
    f, s, c = df["ema_f"], df["ema_s"], df["close"]
    bull = f > s
    gap = (f - s) / s * 100
    price_ok = np.where(bull, c > f, c < f)
    strong = ((_bars_since_flip(np.sign(f - s)) <= fresh_bars) | (gap.abs() > 0.08)) & price_ok
    weak = (gap.abs() < 0.03) | ~price_ok
    ema = (np.where(bull, 1, -1), np.where(strong, 1.0, np.where(weak, 0.2, 0.6)))

    r, r3 = df["rsi"], df["rsi"].shift(3)
    rsi = (np.where(r > 50, 1, -1),
           np.where((r > 50) & (r > r3), np.where(r > 60, 1.0, 0.6),
                    np.where((r < 50) & (r <= r3), np.where(r < 40, 1.0, 0.6), 0.2)))
    rsi_block = ((r >= 75) & (rsi[0] == 1)) | ((r <= 25) & (rsi[0] == -1))

    m, ms, h = df["macd"], df["macd_sig"], df["macd_hist"]
    mbull = m > ms
    aligned = (mbull & (m > 0)) | (~mbull & (m <= 0))
    fresh = _bars_since_flip(np.sign(m - ms)) <= fresh_bars
    macd = (np.where(mbull, 1, -1),
            np.where(aligned & (h.abs() > h.shift().abs()), 1.0, np.where(fresh | aligned, 0.6, 0.2)))

    call = sum(np.where(d == 1, w, 0.0) for d, w in (ema, rsi, macd)) + np.where(df["t15"] > 0, 0.8, 0)
    put = sum(np.where(d == -1, w, 0.0) for d, w in (ema, rsi, macd)) + np.where(df["t15"] < 0, 0.8, 0)

    def score(cl, pt):
        side = np.where(cl >= pt, 1, -1)
        agree = sum(((d == side) & (w > 0.2) & (~rsi_block.values if k == 1 else True)).astype(int)
                    for k, (d, w) in enumerate((ema, rsi, macd)))
        return side, np.where(side == 1, cl, pt) / MAX_VOTES * 100, agree

    base = tuning.cfg("core_conf", 45)
    side, conf, agree = score(call + np.where(df["tday"] > 0, 0.6, 0), put + np.where(df["tday"] < 0, 0.6, 0))
    side2, conf2, agree2 = score(call, put)                      # same, ignoring the daily trend
    use2 = (conf < base) & (conf2 >= tuning.cfg("counter_votes", 3.0) / MAX_VOTES * 100)
    side, agree = np.where(use2, side2, side), np.where(use2, agree2, agree)
    conf = np.where(use2, base, conf)
    out = pd.DataFrame({"side": side, "conf": conf, "agree": agree}, index=df.index)
    out["ok"] = (conf >= base) & (agree >= 2) & (df["st"].values == side)
    return out

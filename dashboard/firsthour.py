"""
First-hour breakout (paper), one NIFTY trade a day at most.

  * 9:15-10:15 sets the day's range. The day is traded only if that range is at least as wide as usual.
  * After 10:15 the first break above the range buys calls, the first break below buys puts (until 14:15).
  * Stop: back inside the range by a set share of its width. No fixed target: winners run until 15:15.
  * Position: the first structure whose planned loss fits the risk limit - a single option, else a debit spread
    (buy one option, sell a further one), which also caps the worst possible loss.
Orders fill at live NSE bid/ask only; never on estimated prices.
"""
from __future__ import annotations

import json
import math

import config
import engine
import tuning
from engine import now_ist, resolve
from paper import charges

SYM, SETUP = "NIFTY", "first-hour breakout"
START, LAST_ENTRY, EXIT = (10, 15), (14, 15), (15, 15)
# offsets in points from the at-the-money strike, in the direction of the trade: (buy, sell or None)
STRUCTURES = [tuple(x) for x in tuning.cfg("fh_structures", [[0, None], [0, 200]])]
WIDE, STOP = tuning.cfg("fh_wide", 1.2), tuning.cfg("fh_stop", 1.0)
MAX_CHASE = 0.15        # skip if the price is already further than this share of the range beyond the level


def is_mine(t):
    return SETUP in (t.get("features") or "")


def day_range(df, today):
    """(high, low, width / average width of up to 10 previous days) from closed 5-minute candles, or None."""
    m = df.index.hour * 60 + df.index.minute
    first = df[m < 615]
    g = first.groupby(first.index.normalize())
    d = g.agg(h=("high", "max"), l=("low", "min"), o=("open", "first"), n=("close", "size"))
    d = d[d.n >= 11]
    if today not in d.index:
        return None
    width = (d.h - d.l) / d.o
    prev = width[width.index < today].tail(10)
    if len(prev) < 5:
        return None
    return float(d.h[today]), float(d.l[today]), float(width[today] / prev.mean())


class FirstHour:
    def __init__(self, paper, feed, tg, rs, save):
        self.paper, self.feed, self.tg, self.rs, self.save = paper, feed, tg, rs, save
        self.day, self.levels, self.done, self.note, self.next_try = None, None, None, "", 0

    # ── helpers ──
    def _finish(self, why):
        self.done, self.note = True, why
        self.paper.log(f"First-hour breakout: {why}")

    def _quote(self, strike, kind, expiry, side):
        ch = self.feed.chain(SYM, expiry)
        if not ch or not engine.option_quote(ch, strike, kind):
            return None
        return self.feed.option_price(SYM, strike, kind, expiry, side=side)

    def _legs(self, t):
        return json.loads(t["features"])["legs"]

    def value(self, t, closing=True):
        """Net price per unit if closed now (sell the bought leg at the bid, buy back the sold leg at the ask)."""
        total, px = 0.0, []
        for l in self._legs(t):
            q = self._quote(l["strike"], t["kind"], t["expiry"], "bid" if l["q"] > 0 else "ask")
            if not q:
                return None, None
            px.append(q[0]); total += l["q"] * q[0]
        return round(total, 2), px

    # ── every second ──
    def tick(self):
        if not config.FIRST_HOUR_ENABLED:
            return
        n = now_ist(); hm = (n.hour, n.minute); today = n.strftime("%Y-%m-%d")
        if self.day != today:
            self.day, self.levels, self.done, self.note, self.next_try = today, None, None, "waiting for 10:15", 0
        mine = [t for t in self.paper.open_trades() if is_mine(t)]
        spot = self.feed.get_spot(SYM)
        for t in mine:
            self.manage(t, spot, hm)
        if mine or self.done or hm < START or not spot:
            return
        if any(is_mine(t) for t in self.paper.trades_today()):
            self.done, self.note = True, "today's trade is finished"
            return
        if hm >= LAST_ENTRY:
            return self._finish("no breakout before 14:15 - no trade today")
        if self.levels is None:
            if n.timestamp() < self.next_try:
                return
            self.next_try = n.timestamp() + 5
            df = engine.closed_candles(engine.yahoo_candles(resolve(SYM)["yahoo"], "5m", "60d"), "5m")
            r = day_range(df, engine.pd.Timestamp(today))
            if r is None:
                if hm >= (10, 25):
                    self._finish("first-hour candles not available - no trade today")
                return
            h, l, ratio = r
            if ratio < WIDE:
                return self._finish(f"first hour too quiet ({h - l:.0f} pts, {ratio:.2f}x usual) - no trade today")
            self.levels = (h, l)
            self.note = f"watching {l:.0f} - {h:.0f} ({ratio:.2f}x usual width)"
            self.paper.log(f"First-hour breakout: {self.note}")
            self.tg.send(f"👀 <b>First-hour range {l:.0f} - {h:.0f}</b> ({ratio:.2f}x usual)\n"
                         f"Above {h:.0f} = CALL | below {l:.0f} = PUT | valid until 14:15")
        h, l = self.levels
        side = 1 if spot >= h else -1 if spot <= l else 0
        if side:
            self.enter(side, spot, h, l)

    def enter(self, side, spot, h, l):
        level = h if side > 0 else l
        if abs(spot - level) > MAX_CHASE * (h - l):
            return self._finish(f"price was already {abs(spot - level):.0f} pts past the level - not chasing")
        ch = self.feed.chain(SYM, None)
        if not ch:
            return                                              # no live option prices yet: try again next second
        exp, kind = ch["expiry"], "CE" if side > 0 else "PE"
        stop = spot - side * STOP * (h - l)
        risk_pts, atm = abs(spot - stop), round(spot / 50) * 50
        lot = engine.lot_from_chain(ch["records"]["data"], 65) or 65
        eq, _ = self.paper.equity()
        limit, best = eq * config.MAX_RISK_ONE_LOT, None
        for buy, sell in STRUCTURES:
            legs, debit, delta, cost = [], 0.0, 0.0, 0.0
            for off, q in ((buy, 1), (sell, -1)):
                if off is None:
                    continue
                k = atm + side * off
                p = self._quote(k, kind, exp, "ask" if q > 0 else "bid")
                if not p:
                    return
                legs.append({"strike": k, "q": q, "entry": p[0]})
                debit += q * p[0]; delta += q * abs(p[1]["delta"])
                cost += charges(p[0], lot, "BUY" if q > 0 else "SELL")
            risk = min(delta * risk_pts, debit) * lot + 2 * cost
            best = risk if best is None else min(best, risk)
            margin = debit * lot + (config.SPREAD_MARGIN if sell is not None else 0)
            if risk <= limit and margin <= self.paper.cash():
                break
        else:
            return self._finish(f"too risky for this account: smallest version risks {self.rs(best)}, limit {self.rs(limit)}")
        lots = max(1, math.floor(eq * config.RISK_PER_TRADE / risk))
        lots = min(lots, max(1, math.floor(self.paper.cash() / margin)))
        plan = {"sl": round(stop, 2), "t1": 0, "target": 0, "risk_pts": round(risk_pts, 2)}
        tid = self.paper.open_trade(SYM, "CALL" if side > 0 else "PUT", {"kind": kind, "strike": legs[0]["strike"], "expiry": exp},
                                    lots, lot, round(debit, 2), spot, plan, 0,
                                    {"setup": SETUP, "legs": legs, "fill_delta": round(delta, 3), "range": [l, h]}, "first hour",
                                    ch=round(cost * lots, 2))
        self.done, self.note = True, f"trade #{tid} open"
        name = f"{legs[0]['strike']} {kind}" + (f" / sell {legs[1]['strike']} {kind}" if len(legs) > 1 else "")
        self.paper.log(f"ENTRY #{tid} {SYM} {name} x{lots} @ {debit:.2f} (spot {spot}, stop {stop:.1f}) [{SETUP}]")
        self.tg.send(f"✅ <b>BUY #{tid} {SYM} {name}</b>\n{SETUP}: {'above' if side > 0 else 'below'} {level:.0f}\n"
                     f"Qty {lots * lot} | Net price Rs {debit:.2f} | Spot {spot}\nStop at spot {stop:.0f}, exit by 15:15\n"
                     f"Planned max loss ~{self.rs(risk * lots)} (limit {self.rs(limit)})")
        self.save(f"entry #{tid}")

    def manage(self, t, spot, hm):
        val, _ = self.value(t)
        if val is not None:
            self.paper.fh_marks[t["id"]] = val
        if hm >= EXIT:
            return self.close(t, "Time exit 3:15 PM", spot)
        if spot and ((spot <= t["spot_sl"]) if t["side"] == "CALL" else (spot >= t["spot_sl"])):
            self.close(t, "Stop-loss hit", spot)

    def close(self, t, reason, spot=None):
        val, px = self.value(t)
        if val is None:
            return                                              # no live quote: retried next second
        spot, qty = spot or t["entry_spot"], t["qty_open"]
        ch = sum(charges(p, qty, "SELL" if l["q"] > 0 else "BUY") for l, p in zip(self._legs(t), px))
        self.paper.sell(t, qty, max(val, 0.0), spot, reason, close=True, ch=round(ch, 2))
        self.paper.fh_marks.pop(t["id"], None)
        r = self.paper.q("SELECT * FROM trades WHERE id=?", (t["id"],))[0]
        self.note = f"trade #{t['id']} closed: {self.rs(r['net_pnl'])}"
        self.paper.log(f"EXIT #{t['id']} {SYM} {reason} @ {val} net {r['net_pnl']:.2f} [{SETUP}]")
        self.tg.send(f"{'✅' if r['net_pnl'] > 0 else '❌'} <b>EXIT #{t['id']} {SYM}</b> - {reason}\n"
                     f"Net price {t['entry_price']} -> {val}\nNet P&amp;L: <b>{self.rs(r['net_pnl'])}</b> (charges {self.rs(r['charges'])})")
        self.save(f"exit #{t['id']}")

    def text(self):
        return f"First-hour breakout: {self.note or 'waiting for the market'}" if config.FIRST_HOUR_ENABLED else ""

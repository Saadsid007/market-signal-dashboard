"""
Weekly NIFTY iron condor (paper) - added 17-Dec-2026. Runs alongside the daily intraday trades.

Status: no NEW condors since 25-Dec-2026 (CONDOR_OPEN_NEW=0). The first long-history test used fixed-point strikes, which
overstated the result; with strikes scaled to the index level it is roughly break-even. An open one is still managed.

Rules (one condor per weekly expiry, 1 lot by default):
  * Open between 15:00 and 15:20 when the nearest expiry at least 2 days away is at most 8 days away
    (normally on expiry day, into the next week's expiry). Never opens on estimated prices.
  * Sell CE at ATM + SHORT and PE at ATM - SHORT; buy CE/PE a further WING away (the hedge caps the loss).
  * Stop-loss: close everything if the loss reaches SL x the credit received (checked every few seconds).
  * Otherwise close at 15:00 on the expiry day, then the next condor opens.
Sells fill at the bid, buys at the ask; every order pays the paper broker's charges.
"""
from __future__ import annotations

import json
import time

import config
import engine
from engine import now_ist, resolve
from paper import charges, now_s

SYM = "NIFTY"


def _quote(feed, strike, kind, expiry):
    ch = feed.chain(SYM, expiry)
    return engine.option_quote(ch, strike, kind) if ch else None


class Condor:
    def __init__(self, paper, feed, tg, rs):
        self.paper, self.feed, self.tg, self.rs = paper, feed, tg, rs
        self.last_check = 0.0
        self.mark = {}           # condor id -> {"close_cost":..., "pnl":...}

    # ── records ──
    def open_one(self):
        r = self.paper.q("SELECT * FROM condors WHERE status='OPEN' ORDER BY id DESC LIMIT 1")
        return r[0] if r else None

    def expiry_needed(self):
        c = self.open_one()
        return c["expiry"] if c else None

    def target_expiry(self):
        try:
            exp, _ = engine.pick_expiry(resolve(SYM))
        except Exception:
            return None
        from datetime import datetime
        days = (datetime.strptime(exp, "%d-%b-%Y").date() - now_ist().date()).days
        return exp if 2 <= days <= 8 else None

    # ── every second (throttled) ──
    def tick(self):
        if not config.CONDOR_ENABLED or time.time() - self.last_check < config.CONDOR_CHECK_SEC:
            return
        self.last_check = time.time()
        n = now_ist(); hm = (n.hour, n.minute)
        c = self.open_one()
        if c:
            self.manage(c, n, hm)
        elif config.CONDOR_OPEN_NEW and (15, 0) <= hm <= (15, 20):
            self.try_open()

    def try_open(self):
        exp = self.target_expiry()
        if not exp or self.paper.q("SELECT id FROM condors WHERE expiry=?", (exp,)):
            return                          # nothing suitable, or this week's condor was already traded
        spot = self.feed.get_spot(SYM)
        ch = self.feed.chain(SYM, None)
        if not spot or not ch or ch.get("expiry") != exp:
            try:
                ch = engine.option_chain(resolve(SYM), exp, ttl=5)
            except Exception:
                return
        atm = round(spot / 50) * 50
        S, W = config.CONDOR_SHORT, config.CONDOR_WING
        legs = [{"kind": "CE", "strike": atm + S, "qty": -1}, {"kind": "PE", "strike": atm - S, "qty": -1},
                {"kind": "CE", "strike": atm + S + W, "qty": 1}, {"kind": "PE", "strike": atm - S - W, "qty": 1}]
        lot = engine.lot_from_chain(ch["records"]["data"], 65) or 65
        q_lot = lot * config.CONDOR_LOTS
        credit, ch_total = 0.0, 0.0
        for l in legs:
            q = engine.option_quote(ch, l["strike"], l["kind"])
            if not q or not q.get("bid") or not q.get("ask"):
                self.paper.log(f"Condor skipped: no live quote for {l['strike']} {l['kind']}", "WARN")
                return
            px = q["bid"] if l["qty"] < 0 else q["ask"]
            l["entry"] = px
            credit += -l["qty"] * px
            ch_total += charges(px, q_lot, "SELL" if l["qty"] < 0 else "BUY")
        if credit < config.CONDOR_MIN_CREDIT:
            self.paper.log(f"Condor skipped: credit only {credit:.2f} pts", "WARN")
            return
        margin = (W - credit) * q_lot + 5000
        if margin > self.paper.cash():
            self.paper.log("Condor skipped: not enough free cash for margin", "WARN")
            return
        cid = self.paper.x(
            "INSERT INTO condors (status,expiry,entry_time,entry_spot,legs,credit,lots,lot_size,margin,charges,net_pnl) "
            "VALUES ('OPEN',?,?,?,?,?,?,?,?,?,?)",
            (exp, now_s(), spot, json.dumps(legs), round(credit, 2), config.CONDOR_LOTS, lot, round(margin), round(ch_total, 2),
             round(-ch_total, 2)))
        self.paper.log(f"CONDOR #{cid} opened exp {exp}: sell {atm + S} CE / {atm - S} PE, buy {atm + S + W} CE / "
                       f"{atm - S - W} PE, credit {credit:.2f} pts (spot {spot})")
        sl_rs = config.CONDOR_SL * credit * q_lot
        self.tg.send(f"🦅 <b>Weekly iron condor #{cid} opened</b> (exp {exp})\n"
                     f"Sell {atm + S} CE @ {legs[0]['entry']} | Sell {atm - S} PE @ {legs[1]['entry']}\n"
                     f"Buy {atm + S + W} CE @ {legs[2]['entry']} | Buy {atm - S - W} PE @ {legs[3]['entry']}\n"
                     f"Credit: {credit:.2f} pts = {self.rs(credit * q_lot)} | NIFTY {spot}\n"
                     f"Profit if NIFTY stays between {atm - S} and {atm + S} | Stop-loss at -{self.rs(sl_rs)}\n"
                     f"Max possible loss (hedged): {self.rs((W - credit) * q_lot)}")
        self.paper.x("INSERT INTO events VALUES (?,?,?)", (now_s(), "INFO", f"condor {cid} open"))

    def close_cost(self, c):
        """Cost (pts) to close now: buy back shorts at the ask, sell longs at the bid. None if no live quotes."""
        legs = json.loads(c["legs"])
        cost = 0.0
        for l in legs:
            q = _quote(self.feed, l["strike"], l["kind"], c["expiry"])
            if not q or not q.get("bid") or not q.get("ask"):
                return None, legs
            l["now"] = q["ask"] if l["qty"] < 0 else q["bid"]
            cost += l["now"] if l["qty"] < 0 else -l["now"]   # buy back shorts, sell longs
        return cost, legs

    def manage(self, c, n, hm):
        cost, legs = self.close_cost(c)
        if cost is None:
            return
        q_lot = c["lots"] * c["lot_size"]
        pnl_pts = c["credit"] - cost
        self.mark[c["id"]] = {"close_cost": round(cost, 2), "pnl": round(pnl_pts * q_lot + c["net_pnl"], 2)}
        from datetime import datetime
        expiry_day = datetime.strptime(c["expiry"], "%d-%b-%Y").date() == n.date()
        if pnl_pts <= -config.CONDOR_SL * c["credit"]:
            self.close(c, legs, cost, f"Stop-loss ({pnl_pts:.1f} pts)")
        elif expiry_day and hm >= (15, 0):
            self.close(c, legs, cost, "Weekly expiry exit")

    def close(self, c, legs, cost, reason):
        q_lot = c["lots"] * c["lot_size"]
        ch = sum(charges(l["now"], q_lot, "BUY" if l["qty"] < 0 else "SELL") for l in legs)
        gross = (c["credit"] - cost) * q_lot
        net = gross + c["net_pnl"] - ch           # net_pnl already holds -entry charges
        self.paper.x("UPDATE condors SET status='CLOSED', exit_time=?, exit_reason=?, legs=?, exit_cost=?, "
                     "charges=charges+?, net_pnl=? WHERE id=?",
                     (now_s(), reason, json.dumps(legs), round(cost, 2), round(ch, 2), round(net, 2), c["id"]))
        self.mark.pop(c["id"], None)
        self.paper.log(f"CONDOR #{c['id']} closed: {reason}, net {net:.2f}")
        icon = "✅" if net > 0 else "❌"
        self.tg.send(f"{icon} <b>Iron condor #{c['id']} closed</b> - {reason}\n"
                     f"Credit {c['credit']:.2f} pts, closed for {cost:.2f} pts\n"
                     f"Net P&amp;L: <b>{self.rs(net)}</b> (charges {self.rs(c['charges'] + ch)})")

    # ── reporting ──
    def open_pnl(self):
        return sum(m["pnl"] for m in self.mark.values())

    def summary(self):
        c = self.open_one()
        closed = self.paper.q("SELECT * FROM condors WHERE status='CLOSED' ORDER BY id")
        wins = [x for x in closed if x["net_pnl"] > 0]
        out = {"enabled": config.CONDOR_ENABLED, "closed": len(closed), "wins": len(wins),
               "net": round(sum(x["net_pnl"] for x in closed), 2),
               "settings": {"short": config.CONDOR_SHORT, "wing": config.CONDOR_WING, "sl": config.CONDOR_SL,
                            "lots": config.CONDOR_LOTS},
               "history": self.paper.q("SELECT id,expiry,entry_time,exit_time,exit_reason,credit,exit_cost,net_pnl "
                                       "FROM condors ORDER BY id DESC LIMIT 30")}
        if c:
            m = self.mark.get(c["id"], {})
            out["open"] = {**{k: c[k] for k in ("id", "expiry", "entry_time", "entry_spot", "credit", "margin")},
                           "legs": json.loads(c["legs"]), "close_cost": m.get("close_cost"), "pnl": m.get("pnl"),
                           "stop_at": round(-config.CONDOR_SL * c["credit"] * c["lots"] * c["lot_size"])}
        return out

    def status_text(self):
        s = self.summary()
        lines = [f"<b>Weekly iron condor</b> ({'ON' if s['enabled'] else 'OFF'}) - closed {s['closed']}, "
                 f"wins {s['wins']}, net {self.rs(s['net'])}"]
        o = s.get("open")
        if o:
            lg = " | ".join(f"{'S' if l['qty'] < 0 else 'B'} {l['strike']}{l['kind']}" for l in o["legs"])
            lines.append(f"OPEN #{o['id']} exp {o['expiry']}: {lg}\nCredit {o['credit']} pts | "
                         f"P&amp;L now {self.rs(o['pnl'] or 0)} | stop at {self.rs(o['stop_at'])}")
        else:
            lines.append("No open condor" + (" - the next one opens 15:00-15:20 on expiry day." if config.CONDOR_OPEN_NEW else "; no new ones will be opened."))
        return "\n".join(lines)

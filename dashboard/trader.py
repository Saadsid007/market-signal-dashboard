"""
Live feed + paper trader.

LiveFeed  polls NSE for index spot (every ~2 s) and option chains (every ~8 s).
Trader    runs every 1 second:
            * on every closed candle -> run the full analysis, maybe arm a pending order
            * every second           -> check entry triggers, stop-loss, T1, target, time exit
            * logs everything to SQLite and sends Telegram alerts
"""
from __future__ import annotations

import math
import threading
import time
import traceback
from datetime import datetime, timedelta

import backup
import config
import engine
import ml
from engine import IST, CFG, TF_MIN, now_ist, resolve
from news import brain
from paper import charges, Paper, now_s
from telegram_bot import tg, rs
from condor import Condor
import firsthour


# ─────────────────────────── LIVE FEED ───────────────────────────
class LiveFeed:
    def __init__(self, symbols):
        self.symbols = symbols
        self.spot = {}         # sym -> (price, epoch)
        self.chains = {}       # (sym, expiry) -> chain
        self.extra = set()     # (sym, expiry) pairs needed for open positions
        self.lock = threading.Lock()
        self.errors = 0
        self.last_ok = None
        self.source = "NSE"

    def market_hours(self):
        n = now_ist()
        return engine.is_trading_day(n.date()) and (9, 13) <= (n.hour, n.minute) <= (15, 32)

    def _spot_loop(self):
        while True:
            delay = config.SPOT_POLL_SEC if self.market_hours() else 60
            try:
                data = engine.all_indices(ttl=max(1.0, config.SPOT_POLL_SEC - 0.5))
                t = time.time()
                with self.lock:
                    for s in self.symbols:
                        sy = resolve(s)
                        if sy["is_index"]:
                            row = next((d for d in data if d.get("index") == sy["index_name"]), None)
                            if row and row.get("last"):
                                self.spot[s] = (float(row["last"]), t)
                self.errors = 0
                self.last_ok = now_s()
                self.source = "NSE"
            except Exception:
                self.errors += 1
                # NSE unreachable -> use Yahoo for spot so trading continues
                try:
                    t = time.time()
                    with self.lock:
                        for s in self.symbols:
                            self.spot[s] = (engine.yahoo_spot(resolve(s)), t)
                    self.last_ok = now_s()
                    self.source = "Yahoo (NSE unreachable)"
                    delay = max(3.0, config.SPOT_POLL_SEC)
                except Exception:
                    delay = min(30, delay * (1 + self.errors))
            time.sleep(delay)

    def _chain_loop(self):
        while True:
            delay = config.CHAIN_POLL_SEC if self.market_hours() else 120
            try:
                pairs = {(s, None) for s in self.symbols} | set(self.extra)
                for s, exp in pairs:
                    ch = engine.option_chain(resolve(s), exp, ttl=max(1.0, config.CHAIN_POLL_SEC - 1))
                    with self.lock:
                        self.chains[(s, ch["expiry"])] = ch
                        self.chains[(s, None)] = self.chains.get((s, None)) if exp else ch
                        if not resolve(s)["is_index"]:   # stocks: spot comes from the chain
                            self.spot[s] = (float(ch["records"]["underlyingValue"]), time.time())
                self.errors = 0
            except Exception:
                self.errors += 1
                delay = min(60, delay * (1 + self.errors))
            time.sleep(delay)

    def start(self):
        threading.Thread(target=self._spot_loop, daemon=True, name="feed-spot").start()
        threading.Thread(target=self._chain_loop, daemon=True, name="feed-chain").start()

    def get_spot(self, sym):
        with self.lock:
            v = self.spot.get(sym)
        return v[0] if v else None

    def chain(self, sym, expiry=None):
        with self.lock:
            return self.chains.get((sym, expiry))

    def option_price(self, sym, strike, kind, expiry, side="mid"):
        """Option price estimate = last chain quote, adjusted by delta for the spot move since then."""
        ch = self.chain(sym, expiry)
        if not ch:
            try:
                ch = engine.option_chain(resolve(sym), expiry, ttl=5)
            except Exception:
                ch = None
        q = engine.option_quote(ch, strike, kind) if ch else None
        if not q:
            # NSE unreachable or strike missing -> Black-Scholes estimate from live spot + India VIX
            spot_now = self.get_spot(sym)
            if not spot_now:
                return None
            q = engine.synthetic_quote(resolve(sym), spot_now, strike, kind, expiry)
            base = {"bid": q["bid"], "ask": q["ask"]}.get(side, q["ltp"])
            return base, q
        spot_now = self.get_spot(sym) or q["spot"]
        adj = q["delta"] * (spot_now - q["spot"])
        base = {"bid": q["bid"], "ask": q["ask"]}.get(side, q["ltp"])
        return max(round(base + adj, 2), 0.05), q


# ─────────────────────────── TRADER ───────────────────────────
class Trader:
    def __init__(self):
        self.paper = Paper()
        self.symbols = config.PAPER_SYMBOLS
        self.tf = config.PAPER_TF
        self.feed = LiveFeed(self.symbols)
        self.pending = {}          # sym -> pending order dict
        self.last_candle = {}      # sym -> last processed candle ts
        self.last_analysis = {}    # sym -> analysis dict (no chart)
        self.cooldown = {}         # sym -> epoch until which no entry
        self.flags = {}            # one-off daily actions
        self.status = "starting"
        self.last_tick = None
        self.marks = {}
        self.condor = Condor(self.paper, self.feed, tg, rs)
        self.fh = firsthour.FirstHour(self.paper, self.feed, tg, rs, self.save_records)

    # ── helpers ──
    def started(self):
        try:
            start = datetime.strptime(self.paper.get("start", config.PAPER_START), "%Y-%m-%d %H:%M").replace(tzinfo=IST)
        except Exception:
            return True
        return now_ist() >= start

    def _flag(self, name):
        """True once per day. Stored with the records, so a restart does not repeat the message."""
        today, key = str(now_ist().date()), f"flag:{name}"
        if self.paper.get(key) == today:
            return False
        self.paper.set(key, today)
        return True

    def offline_minutes(self):
        """Minutes since the bot was last alive, or None if unknown."""
        try:
            last = datetime.strptime(self.paper.get("heartbeat"), "%Y-%m-%d %H:%M:%S")
            return (now_ist().replace(tzinfo=None) - last).total_seconds() / 60
        except Exception:
            return None

    def features(self, a):
        v = a["verdict"]
        f = {"conf": v["confidence"], "agree": v["agree"], "votes_call": v["votes"]["CALL"], "votes_put": v["votes"]["PUT"],
             "htf": v["htf_trend"], "daily": v["daily_trend"], "fund_score": a["fundamental"]["score"],
             "news_score": (a.get("news") or {}).get("score"), "news_risk": (a.get("news") or {}).get("risk"),
             "atr": a["atr"], "spot": a["spot"], "minute_of_day": now_ist().hour * 60 + now_ist().minute,
             "weekday": now_ist().weekday()}
        for s in a["signals"]:
            f[f"{s['key']}_action"] = s["action"]
            f[f"{s['key']}_strength"] = s["strength"]
            for k, val in s["values"].items():
                f[f"{s['key']}_{k}"] = val
        return f

    # ── main loop ──
    def run(self):
        self.feed.start()
        self.update_perf_context()
        if ml.needs_training():
            ml.train_async(self.on_trained)
        brain.refresh(force=True)
        st = self.paper.stats()
        gap = self.offline_minutes()
        # routine restarts (every ~6 h) are silent; only speak up when the bot was really away
        if gap is None or gap > 45:
            tg.send("🤖 <b>Bot is online</b>" + (f" (was offline {gap / 60:.1f} hours)" if gap else "") +
                    f"\nEquity: {rs(st['equity'])} | Send /help for commands.")
        self.paper.log(f"Bot started. Symbols={self.symbols} tf={self.tf}")
        last_eq = last_hb = 0
        while True:
            t0 = time.time()
            try:
                self.tick()
                if time.time() - last_hb > 60:
                    self.paper.set("heartbeat", now_s())
                    last_hb = time.time()
                if time.time() - last_eq > 60 and self.feed.market_hours():
                    self.paper.snapshot_equity(self.marks)
                    last_eq = time.time()
            except Exception as e:
                self.paper.log(f"Loop error: {e}\n{traceback.format_exc()[-800:]}", "ERROR")
            self.last_tick = now_s()
            time.sleep(max(0.05, config.LOOP_SEC - (time.time() - t0)))

    def tick(self):
        n = now_ist()
        hm = (n.hour, n.minute)
        trading_day = engine.is_trading_day(n.date())
        if not trading_day or hm < (9, 15) or hm >= (15, 31):
            self.status = "idle - market closed"
            if trading_day and hm >= (15, 31):
                self.end_of_day()
            if hm >= (6, 0) and hm < (9, 15) and trading_day and self._flag("morning"):
                self.morning_brief()
            return
        if not self.started():
            self.status = f"waiting - paper trading starts {self.paper.get('start')}"
            return
        self.status = "live - monitoring every second"

        # news refresh (internally rate limited)
        if self.last_analysis:
            a = next(iter(self.last_analysis.values()))
            ctx = f"{a['symbol']} spot {a['spot']}, day change {a['day_change']}%, signal {a['verdict']['action']}"
        else:
            ctx = ""
        if time.time() - brain.last > 300:
            brain.last = time.time()  # mark now so only one refresh thread starts
            threading.Thread(target=brain.refresh, args=(ctx, True), daemon=True).start()

        # register expiries of open positions with the feed
        opens = self.paper.open_trades()
        self.feed.extra = {(t["symbol"], t["expiry"]) for t in opens}
        if self.condor.expiry_needed():
            self.feed.extra |= {("NIFTY", self.condor.expiry_needed())}

        # weekly iron condor (main strategy)
        self.condor.tick()
        self.paper.condor_open_pnl = self.condor.open_pnl()

        self.fh.tick()                              # stops first: nothing slow may run before them
        opens = [t for t in self.paper.open_trades() if not firsthour.is_mine(t)]
        self.manage_pending()
        self.manage_open(opens)
        for sym in self.symbols:
            self.on_candle(sym)

    # ── new candle -> analysis ──
    def on_candle(self, sym):
        mins = TF_MIN[self.tf]
        n = now_ist().replace(tzinfo=None)
        # candle boundary + 6 s grace for the data source to publish the closed candle
        boundary = n.replace(second=0, microsecond=0) - timedelta(minutes=n.minute % mins)
        if (n - boundary).total_seconds() < 6:
            return
        if self.last_candle.get(sym) == boundary:
            return
        try:
            a = engine.analyze(sym, self.tf, with_fundamentals=True, with_chart=False, news=brain.get())
        except Exception as e:
            self.paper.log(f"{sym}: analysis failed: {e}", "WARN")
            self.last_candle[sym] = boundary  # try again next candle
            return
        want = str(boundary - timedelta(minutes=mins))
        got = a["verdict"].get("rule_candle")
        if got and got < want and boundary.strftime("%H:%M") > "09:15" and (n - boundary).total_seconds() < 90:
            return                          # the data source has not published the closed candle yet - ask again
        self.last_candle[sym] = boundary
        self.last_analysis[sym] = a
        self.decide(sym, a)

    def decide(self, sym, a):
        v = a["verdict"]
        feats = self.features(a)
        candle = a["last_candle"]
        opens = [t for t in self.paper.open_trades() if t["symbol"] == sym and not firsthour.is_mine(t)]

        # 1) exit on a confirmed opposite signal (tested rule)
        for t in opens:
            if v["action"] in ("CALL", "PUT") and v["action"] != t["side"]:
                self.exit_trade(t, "Opposite signal")
        # 2) smart profit exit: big open profit after 15+ min -> book it and free the slot for a new trade
        for t in self.paper.open_trades():
            if t["symbol"] != sym or not t["risk_pts"] or firsthour.is_mine(t):
                continue
            sd = 1 if t["side"] == "CALL" else -1
            gain = (a["last_close"] - t["entry_spot"]) * sd
            try:
                held = (now_ist().replace(tzinfo=None) - datetime.strptime(t["entry_time"][:19], "%Y-%m-%d %H:%M:%S")).total_seconds() / 60
            except Exception:
                held = 0
            if CFG["take_r"] > 0 and held >= CFG["take_min"] and gain >= CFG["take_r"] * t["risk_pts"]:
                self.exit_trade(t, f"Smart profit booking (+{gain / t['risk_pts']:.1f}R after {held:.0f} min)")
        # 3) after T1: trail the stop behind the candle close (tight trail = fast booking)
        for t in self.paper.open_trades():
            if t["symbol"] != sym or not t["t1_done"]:
                continue
            gap = CFG["trail_atr"] * a["atr"]
            if t["side"] == "CALL":
                new = round(a["last_close"] - gap, 2)
                if new > t["spot_sl"]:
                    self.paper.update_trade(t["id"], spot_sl=new)
                    self.paper.log(f"Trail #{t['id']} {sym}: SL raised to {new}")
            else:
                new = round(a["last_close"] + gap, 2)
                if new < t["spot_sl"]:
                    self.paper.update_trade(t["id"], spot_sl=new)
                    self.paper.log(f"Trail #{t['id']} {sym}: SL lowered to {new}")

        if v["action"] not in ("CALL", "PUT"):
            self.paper.log_signal(sym, candle, v, "NO TRADE", "; ".join(v["reasons"][-4:]), feats)
            return

        ok, why = self.can_enter(sym, a)
        if not ok:
            self.paper.log_signal(sym, candle, v, "SKIPPED", why, feats)
            return
        plan, opt = v["plan"], (v["plan"].get("option") or {})
        if not opt:
            self.paper.log_signal(sym, candle, v, "SKIPPED", "no option quote", feats)
            return
        expires = datetime.now(IST) + timedelta(minutes=TF_MIN[self.tf] * config.PENDING_VALID_CANDLES)
        self.pending[sym] = {"side": v["side"], "plan": plan, "opt": opt, "conf": v["confidence"],
                             "features": feats, "candle": candle, "expires": expires, "lot": a["lot"], "ml_prob": v.get("ml_prob"),
                             "created": now_s()}
        self.paper.log_signal(sym, candle, v, "ARMED", f"trigger {plan['entry']}", feats)
        self.paper.log(f"{sym} {v['side']} armed: trigger spot {plan['entry']} ({opt['symbol']}) conf {v['confidence']}%")
        tg.send(f"📡 <b>{sym} {v['side']} signal</b> - {v.get('setup') or 'v3'} ({v['confidence']}% confidence)\n"
                f"Option: <b>{opt['symbol']}</b> exp {opt['expiry']} | premium now Rs {opt['ltp']}\n"
                f"Buy when spot {'above' if v['side'] == 'CALL' else 'below'} <b>{plan['entry']}</b> "
                f"(valid till {expires.strftime('%H:%M')})\n"
                f"SL {plan['sl']} | T1 {plan['t1']} | Target {plan['target']}\n"
                f"Premium plan: entry ~{opt['premium_entry']} / SL ~{opt['premium_sl']} / target ~{opt['premium_target']}")

    def can_enter(self, sym, a, armed=False):
        if not config.INTRADAY_ENABLED:
            return False, "old indicator rule is off - the first-hour breakout is trading"
        n = now_ist()
        hm = (n.hour, n.minute)
        if hm < CFG["entry_start"] or (hm >= CFG["entry_end"] and not armed) or hm >= (15, 0):
            return False, "outside entry window"
        if any(t["symbol"] == sym for t in self.paper.open_trades()):
            return False, "already in a position on this symbol"
        if len(self.paper.open_trades()) >= config.MAX_OPEN_POSITIONS:
            return False, "max open positions reached"
        if len(self.paper.trades_today()) >= config.MAX_TRADES_PER_DAY:
            return False, "max trades for today reached"
        eq, _ = self.paper.equity(self.marks)
        if self.paper.pnl_today() <= -config.DAILY_LOSS_LIMIT * self.paper.start_capital:
            return False, "daily loss limit hit - no more trades today"
        if time.time() < self.cooldown.get(sym, 0):
            return False, "cooldown after a loss"
        if engine.news_block_reason(a.get("verdict", {}).get("side"), a.get("news")):
            return False, "news risk block"
        if a["verdict"]["confidence"] < config.MIN_CONFIDENCE:
            return False, "confidence below minimum"
        v = a["verdict"]
        if config.ML_VOTE and v.get("ml_on") and v.get("ml_prob") is not None and v["ml_prob"] < config.ML_MIN_PROB:
            return False, f"ML model gives only {v['ml_prob']*100:.0f}% win chance"
        return True, ""

    def cancel_pending(self, sym, why):
        p = self.pending.pop(sym, None)
        if p:
            self.paper.log(f"{sym} pending {p['side']} cancelled: {why}")
            tg.send(f"⏹ {sym} {p['side']} order cancelled - {why}")

    # ── every second: entries ──
    def manage_pending(self):
        for sym, p in list(self.pending.items()):
            if datetime.now(IST) > p["expires"]:
                self.cancel_pending(sym, "trigger not hit in time")
                continue
            # an armed order stays valid for its full life (as tested); only hard limits can cancel it
            ok, why = self.can_enter(sym, {"verdict": {"confidence": 100, "side": p["side"]}, "news": brain.get()}, armed=True)
            if not ok:
                self.cancel_pending(sym, why)
                continue
            spot = self.feed.get_spot(sym)
            if spot is None:
                continue
            plan = p["plan"]
            trig, risk = plan["entry"], plan["risk_pts"]
            crossed = spot >= trig if p["side"] == "CALL" else spot <= trig
            if not crossed:
                continue
            chase = abs(spot - trig)
            if chase > 0.35 * risk:
                continue  # price ran away - don't chase, wait for it to come back inside the band
            self.fill_entry(sym, p, spot)

    def fill_entry(self, sym, p, spot):
        o = p["opt"]
        res = self.feed.option_price(sym, o["strike"], o["kind"], o["expiry"], side="ask")
        if not res:
            return
        fill, q = res
        plan = dict(p["plan"])
        d = abs(q["delta"]) or 0.6
        # rebuild spot levels around the actual fill spot, keeping the same risk distance
        r = plan["risk_pts"]
        if p["side"] == "CALL":
            plan.update(sl=round(spot - r, 2), t1=round(spot + CFG["t1_r"] * r, 2), target=round(spot + CFG["rr"] * r, 2))
        else:
            plan.update(sl=round(spot + r, 2), t1=round(spot - CFG["t1_r"] * r, 2), target=round(spot - CFG["rr"] * r, 2))
        lot = p["lot"]
        risk_per_lot = d * r * lot
        eq, _ = self.paper.equity(self.marks)
        # size from risk; ONE lot may use up to MAX_RISK_ONE_LOT, otherwise the trade is skipped (never forced)
        lots_cap = math.floor(eq * config.MAX_CAPITAL_PER_TRADE / (fill * lot))
        lots = min(math.floor(eq * config.RISK_PER_TRADE / risk_per_lot) if risk_per_lot > 0 else 0, lots_cap)
        mult, ml_label = ml.size_mult(p.get("ml_prob"))
        if mult == 0:
            self.cancel_pending(sym, f"ML: {ml_label}")
            return
        if lots >= 1 and mult > 1:
            lots = min(lots * mult, lots_cap, max(1, math.floor(eq * config.MAX_RISK_ONE_LOT / risk_per_lot)))
        if lots < 1:
            if lots_cap < 1 or risk_per_lot > eq * config.MAX_RISK_ONE_LOT:
                self.cancel_pending(sym, f"too risky for this account: 1 lot risks {rs(risk_per_lot)}, "
                                         f"limit {rs(eq * config.MAX_RISK_ONE_LOT)}")
                return
            lots = 1
        # day-profit guard: once the day is green, a normal stop-loss may not cost more than the day's profit
        day_profit = self.paper.pnl_today()
        if config.PROTECT_DAY_PROFIT and day_profit > 0:
            fit = math.floor(day_profit / risk_per_lot)
            if fit < 1:
                self.cancel_pending(sym, f"protecting today's profit {rs(day_profit)}: this trade risks {rs(risk_per_lot)}")
                return
            lots = min(lots, fit)
        if fill * lot * lots > self.paper.cash():
            self.cancel_pending(sym, "not enough free cash")
            return
        tid = self.paper.open_trade(sym, p["side"], {**o, "kind": o["kind"]}, lots, lot, fill, spot, plan,
                                    p["conf"], {**p["features"], "fill_delta": q["delta"], "fill_iv": q["iv"]},
                                    p["candle"])
        self.pending.pop(sym, None)
        self.save_records(f"entry #{tid}")
        self.paper.log(f"ENTRY #{tid} {sym} {o['strike']} {o['kind']} x{lots} lots @ {fill} (spot {spot})")
        tg.send(f"✅ <b>BUY #{tid} {sym} {o['strike']} {o['kind']}</b>\n"
                f"Qty: {lots} lot(s) x {lot} = {lots * lot} | Price: Rs {fill}\n"
                f"Capital used: {rs(fill * lots * lot)} | Spot: {spot}\n"
                f"Spot SL {plan['sl']} | T1 {plan['t1']} | Target {plan['target']}\n"
                f"Max risk ~{rs(d * r * lots * lot)}\n"
                f"Risk limit: {rs(eq * config.MAX_RISK_ONE_LOT)} per trade")

    # ── every second: exits ──
    def manage_open(self, opens):
        n = now_ist()
        square_off = (n.hour, n.minute) >= CFG["square_off"]
        for t in opens:
            spot = self.feed.get_spot(t["symbol"])
            if spot is None:
                continue
            res = self.feed.option_price(t["symbol"], t["strike"], t["kind"], t["expiry"], side="bid")
            if not res:
                continue
            bid, _ = res
            self.marks[t["id"]] = bid
            move = (bid - t["entry_price"]) * t["qty_open"]
            if move > (t["max_fav"] or 0) or move < (t["max_adv"] or 0):
                self.paper.update_trade(t["id"], max_fav=max(move, t["max_fav"] or 0), max_adv=min(move, t["max_adv"] or 0))
            up = t["side"] == "CALL"
            hit = lambda lvl: spot >= lvl if up else spot <= lvl
            lost = lambda lvl: spot <= lvl if up else spot >= lvl
            qty = t["qty_open"]
            cost_total = charges(t["entry_price"], qty, "BUY") + charges(bid, qty, "SELL")
            floor = t["entry_price"] * 1.003 + cost_total / qty     # break-even after all charges + 0.3% buffer
            prem_locked = config.PREMIUM_LOCK and t["t1_done"] and (t["max_fav"] or 0) >= cost_total * 1.5
            if square_off:
                self.exit_trade(t, "Time exit 3:15 PM", spot, bid)
            elif prem_locked and bid <= floor:
                self.exit_trade(t, "Profit lock (option price fell back to break-even)", spot, bid)
            elif lost(t["spot_sl"]):
                self.exit_trade(t, "Trailing stop" if t["t1_done"] else "Stop-loss hit", spot, bid)
            elif hit(t["spot_target"]):
                self.exit_trade(t, "Target hit", spot, bid)
            elif not t["t1_done"] and hit(t["spot_t1"]):
                self.book_t1(t, spot, bid)

    def book_t1(self, t, spot, bid):
        lots_half = t["qty_open"] // t["lot_size"] // 2
        if not config.T1_PARTIAL:
            msg = f"profit locked - stop moved above entry, now trailing {CFG['trail_atr']:g} x ATR"
        elif lots_half >= 1:
            qty = lots_half * t["lot_size"]
            pnl = self.paper.sell(t, qty, bid, spot, "T1 partial booking (50%)")
            msg = f"booked {qty} qty at Rs {bid} ({rs(pnl)})"
        else:
            msg = "single lot - holding full qty"
        # move stop past entry: lock lock_r x risk of profit
        sd = 1 if t["side"] == "CALL" else -1
        lock = round(t["entry_spot"] + sd * CFG["lock_r"] * (t["risk_pts"] or 0), 2)
        self.paper.update_trade(t["id"], t1_done=1, sl_at_entry=1, spot_sl=lock)
        self.paper.log(f"T1 #{t['id']} {t['symbol']}: {msg}; SL moved to {lock}")
        self.save_records(f"T1 #{t['id']}")
        tg.send(f"🎯 <b>T1 hit #{t['id']} {t['symbol']} {t['strike']} {t['kind']}</b>\n{msg}\nSL now at spot {lock} (profit locked), trailing from here.")

    # ── manual actions (dashboard button / Telegram) ──
    def close_manual(self, tid=None):
        """Close one open trade by id (or all if tid is None) at the current bid. Returns closed ids."""
        done = []
        for t in self.paper.open_trades():
            if tid is None or t["id"] == tid:
                self.exit_trade(t, "Closed manually by you")
                done.append(t["id"])
        return done

    def cancel_manual(self, sym=None):
        """Cancel an armed (not yet filled) order, or all of them."""
        done = [s for s in list(self.pending) if sym is None or s == sym]
        for s in done:
            self.cancel_pending(s, "cancelled manually by you")
        return done

    def exit_trade(self, t, reason, spot=None, bid=None):
        if firsthour.is_mine(t):
            return self.fh.close(t, reason, self.feed.get_spot(t["symbol"]))
        spot = spot or self.feed.get_spot(t["symbol"]) or t["entry_spot"]
        if bid is None:
            res = self.feed.option_price(t["symbol"], t["strike"], t["kind"], t["expiry"], side="bid")
            bid = res[0] if res else t["entry_price"]
        t = self.paper.q("SELECT * FROM trades WHERE id=?", (t["id"],))[0]
        if t["status"] != "OPEN":
            return
        self.paper.sell(t, t["qty_open"], bid, spot, reason, close=True)
        t = self.paper.q("SELECT * FROM trades WHERE id=?", (t["id"],))[0]
        self.marks.pop(t["id"], None)
        if t["net_pnl"] < 0:
            self.cooldown[t["symbol"]] = time.time() + config.COOLDOWN_MIN * 60
        self.update_perf_context()
        st = self.paper.stats()
        icon = "🟢" if t["net_pnl"] > 0 else "🔴"
        self.paper.log(f"EXIT #{t['id']} {t['symbol']} {reason} @ {bid} net {t['net_pnl']:.2f}")
        self.save_records(f"exit #{t['id']}")
        tg.send(f"{icon} <b>EXIT #{t['id']} {t['symbol']} {t['strike']} {t['kind']}</b> - {reason}\n"
                f"Entry Rs {t['entry_price']} -> Exit Rs {t['avg_exit_price']:.2f}\n"
                f"Net P&amp;L: <b>{rs(t['net_pnl'])}</b> (charges {rs(t['charges'])})\n"
                f"Equity now: {rs(st['equity'])} | Today: {rs(self.paper.pnl_today())}")

    @staticmethod
    def save_records(reason):
        threading.Thread(target=backup.backup, args=(reason, 20), daemon=True).start()

    # ── learning ──
    def on_trained(self, m, err):
        if err:
            self.paper.log(f"ML training failed: {err}", "WARN")
            return
        self.save_records("ML retrained")
        self.paper.log(f"ML retrained: {m.get('samples')} samples, test AUC {m.get('test_auc')}, "
                       f"enabled={m.get('enabled')}")

    def update_perf_context(self):
        rows = self.paper.q("SELECT * FROM trades WHERE status='CLOSED' ORDER BY id DESC LIMIT 10")
        st = self.paper.stats()
        lines = [f"Overall: {st['trades']} trades, win rate {st['win_rate']}%, net Rs {st['net_pnl']:.0f}"]
        for t in rows:
            f = {}
            try:
                f = __import__("json").loads(t["features"] or "{}")
            except Exception:
                pass
            lines.append(f"- {t['entry_time'][5:16]} {t['symbol']} {t['side']} -> {t['exit_reason']}, "
                         f"Rs {t['net_pnl']:.0f} (news score then {f.get('news_score')})")
        brain.perf_context = "\n".join(lines)

    # ── reports ──
    def morning_brief(self):
        nb = brain.refresh(force=True)
        tg.send(f"☀️ <b>Good morning - market opens 9:15</b>\n"
                f"Paper equity: {rs(self.paper.stats()['equity'])}\n"
                f"News bias: {nb['bias']} ({nb['score']:+.2f}), risk {nb['risk']}\n{nb['summary']}")

    def end_of_day(self):
        n = now_ist()
        if (n.hour, n.minute) < (15, 35) or not self._flag("eod"):
            return
        for sym in list(self.pending):
            self.cancel_pending(sym, "market closed")
        self.paper.snapshot_equity(self.marks)
        tg.send(self.report_today())
        self.update_perf_context()
        ml.train_async(self.on_trained)          # learn from today's candles
        threading.Thread(target=backup.backup, args=("end of day", 0, True), daemon=True).start()   # + dated archive copy
        # weekly report on the last trading day of the week
        d = n.date()
        rest = [d + timedelta(days=i) for i in range(1, 5 - d.weekday())] if d.weekday() < 4 else []
        if not any(engine.is_trading_day(x) for x in rest):
            tg.send(self.report_week())

    def report_today(self):
        rows = self.paper.trades_today()
        closed = [t for t in rows if t["status"] == "CLOSED"]
        wins = sum(1 for t in closed if t["net_pnl"] > 0)
        lines = [f"📊 <b>Daily report {now_ist().strftime('%d-%b-%Y')}</b>",
                 f"Trades: {len(closed)} | Wins: {wins} | Losses: {len(closed) - wins}",
                 f"Net P&amp;L today: <b>{rs(sum(t['net_pnl'] for t in rows))}</b>",
                 f"Equity: {rs(self.paper.stats()['equity'])}"]
        for t in rows:
            lines.append(f"#{t['id']} {t['symbol']} {t['strike']:.0f}{t['kind']} {t['side']} "
                         f"{t['entry_price']} -> {t['avg_exit_price'] or '-'} | {rs(t['net_pnl'])} | {t['exit_reason'] or 'OPEN'}")
        lines.append(self.condor.status_text())
        return "\n".join(lines)

    def report_week(self):
        monday = (now_ist() - timedelta(days=now_ist().weekday())).strftime("%Y-%m-%d")
        s = self.paper.stats(since=monday)
        days = [d for d in self.paper.daily_breakdown() if d["day"] >= monday]
        lines = [f"🗓 <b>Weekly report (from {monday})</b>",
                 f"Trades: {s['trades']} | Win rate: {s['win_rate']}%",
                 f"Net P&amp;L: <b>{rs(s['net_pnl'])}</b> | Return: {s['return_pct']}%",
                 f"Avg win {rs(s['avg_win'])} | Avg loss {rs(s['avg_loss'])} | Profit factor {s['profit_factor']}",
                 f"Best {rs(s['best'])} | Worst {rs(s['worst'])} | Charges {rs(s['charges'])}",
                 f"Max drawdown: {s['max_drawdown_pct']}% | Equity: {rs(s['equity'])}"]
        lines += [f"{d['day']}: {d['trades']} trades, {d['wins']} wins, {rs(d['net_pnl'])}" for d in days]
        lines.append(self.condor.status_text())
        return "\n".join(lines)

    def summary(self):
        st = self.paper.stats(marks=self.marks)
        return {"status": self.status, "last_tick": self.last_tick, "started": self.started(),
                "start_at": self.paper.get("start"), "symbols": self.symbols, "tf": self.tf,
                "stats": st, "pnl_today": round(self.paper.pnl_today(), 2),
                "pending": [{"symbol": s, **{k: v for k, v in p.items() if k not in ("features",)},
                             "expires": p["expires"].strftime("%H:%M:%S")} for s, p in self.pending.items()],
                "open": [{**t, "mark": {**self.marks, **self.paper.fh_marks}.get(t["id"]),
                          "live_pnl": round((({**self.marks, **self.paper.fh_marks}.get(t["id"]) or t["entry_price"]) - t["entry_price"]) * t["qty_open"] + t["net_pnl"], 2),
                          "spot": self.feed.get_spot(t["symbol"])} for t in self.paper.open_trades()],
                "feed": {"spots": {s: self.feed.get_spot(s) for s in self.symbols}, "last_ok": self.feed.last_ok,
                         "source": self.feed.source,
                         "errors": self.feed.errors},
                "telegram": tg.enabled, "news": brain.get(), "ml": ml.info(), "condor": self.condor.summary(),
                "intraday_enabled": config.INTRADAY_ENABLED, "first_hour": self.fh.text(),
                "settings": {"capital": self.paper.start_capital, "risk_per_trade": config.RISK_PER_TRADE,
                             "max_trades_day": config.MAX_TRADES_PER_DAY, "max_open": config.MAX_OPEN_POSITIONS,
                             "daily_loss_limit": config.DAILY_LOSS_LIMIT, "min_conf": config.MIN_CONFIDENCE,
                             "ml_min_prob": config.ML_MIN_PROB}}


trader = Trader()


# ─────────────────────────── TELEGRAM COMMANDS ───────────────────────────
def _status(_):
    s = trader.summary()
    st = s["stats"]
    lines = [f"<b>Status:</b> {s['status']}", trader.fh.text(), trader.condor.status_text(),
             f"Equity {rs(st['equity'])} ({st['return_pct']:+.2f}%) | Today {rs(s['pnl_today'])}",
             f"Closed trades {st['trades']} | Win rate {st['win_rate']}% | Open {st['open_positions']}"]
    for t in s["open"]:
        lines.append(f"OPEN #{t['id']} {t['symbol']} {t['strike']:.0f}{t['kind']} @ {t['entry_price']} "
                     f"now {t['mark'] or '-'} | {rs(t['live_pnl'])}")
    for p in s["pending"]:
        lines.append(f"ARMED {p['symbol']} {p['side']} trigger {p['plan']['entry']} till {p['expires']}")
    return "\n".join(lines)


def _signal(args):
    sym = (args[0] if args else "NIFTY").upper()
    a = engine.analyze(sym, trader.tf, with_chart=False, news=brain.get())
    v, p = a["verdict"], a["verdict"]["plan"]
    o = p.get("option") or {}
    return (f"<b>{sym}</b> spot {a['spot']} | <b>{v['action']}</b> ({v['confidence']}%)\n"
            + "\n".join(v["reasons"]) +
            f"\nOption {o.get('symbol', '-')} @ Rs {o.get('ltp', '-')}\n"
            f"Entry {p['entry']} | SL {p['sl']} | T1 {p['t1']} | Target {p['target']}")


def _news(_):
    nb = brain.get()
    heads = "\n".join(f"- {h['title'][:110]}" for h in nb.get("headlines", [])[:6])
    return (f"<b>News bias:</b> {nb['bias']} ({nb['score']:+.2f}) | risk {nb['risk']} | {nb['source']}\n"
            f"{nb['summary']}\n{heads}")


def _close(args):
    if not args:
        return "Usage: /close 3 (trade id) or /close all"
    arg = args[0].lower()
    tid = None if arg == "all" else int(arg) if arg.isdigit() else -1
    if tid == -1:
        return "Usage: /close 3 (trade id) or /close all"
    done = trader.close_manual(tid)
    cancelled = trader.cancel_manual() if tid is None else []
    if not done and not cancelled:
        return "Nothing to close."
    return f"Closed trades: {done or '-'} | Cancelled orders: {cancelled or '-'}"


def _help(_):
    return ("Commands:\n/status - account + open trades\n/today - today's report\n/week - weekly report\n"
            "/signal NIFTY - current signal\n/news - news and AI view\n"
            "/close 3 - close trade #3 now\n/close all - close everything and cancel armed orders\n"
            "/condor - weekly iron condor status\n/help")


tg.on("status", _status)
tg.on("open", _status)
tg.on("today", lambda _: trader.report_today())
tg.on("week", lambda _: trader.report_week())
tg.on("signal", _signal)
tg.on("news", _news)
tg.on("close", _close)
tg.on("condor", lambda _: trader.condor.status_text())
tg.on("help", _help)
tg.on("start", _help)

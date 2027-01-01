"""
Paper trading account + permanent record (SQLite).

Tables
  account   key/value (starting capital, start time)
  trades    every paper trade, open or closed, with full detail
  fills     every buy/sell fill (entry, partial booking, exit) with charges
  signals   every signal the bot saw and what it decided (taken / skipped + why)
  equity    equity snapshots for the equity curve
  events    log of everything the bot did
"""
from __future__ import annotations

import csv
import io
import json
import sqlite3
import threading
from datetime import datetime

import config
from engine import IST

SCHEMA = """
CREATE TABLE IF NOT EXISTS account (k TEXT PRIMARY KEY, v TEXT);
CREATE TABLE IF NOT EXISTS trades (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  symbol TEXT, side TEXT, kind TEXT, strike REAL, expiry TEXT,
  lot_size INTEGER, lots INTEGER, qty_open INTEGER,
  signal_time TEXT, entry_time TEXT, entry_spot REAL, entry_price REAL,
  spot_sl REAL, spot_t1 REAL, spot_target REAL, risk_pts REAL,
  t1_done INTEGER DEFAULT 0, sl_at_entry INTEGER DEFAULT 0,
  status TEXT, exit_time TEXT, exit_reason TEXT,
  avg_exit_price REAL, gross_pnl REAL DEFAULT 0, charges REAL DEFAULT 0, net_pnl REAL DEFAULT 0,
  max_fav REAL DEFAULT 0, max_adv REAL DEFAULT 0,
  confidence INTEGER, features TEXT
);
CREATE TABLE IF NOT EXISTS fills (
  id INTEGER PRIMARY KEY AUTOINCREMENT, trade_id INTEGER, ts TEXT, action TEXT,
  qty INTEGER, price REAL, spot REAL, charges REAL, note TEXT
);
CREATE TABLE IF NOT EXISTS signals (
  id INTEGER PRIMARY KEY AUTOINCREMENT, ts TEXT, symbol TEXT, candle TEXT, action TEXT, side TEXT,
  confidence INTEGER, decision TEXT, reason TEXT, features TEXT
);
CREATE TABLE IF NOT EXISTS equity (ts TEXT, equity REAL, cash REAL, open_pnl REAL);
CREATE TABLE IF NOT EXISTS events (ts TEXT, level TEXT, msg TEXT);
CREATE TABLE IF NOT EXISTS condors (
  id INTEGER PRIMARY KEY AUTOINCREMENT, status TEXT, expiry TEXT, entry_time TEXT, entry_spot REAL,
  legs TEXT, credit REAL, lots INTEGER, lot_size INTEGER, margin REAL, exit_time TEXT, exit_reason TEXT,
  exit_cost REAL, charges REAL DEFAULT 0, net_pnl REAL DEFAULT 0
);
"""


def now_s():
    return datetime.now(IST).strftime("%Y-%m-%d %H:%M:%S")


def charges(price, qty, side):
    """Approximate Indian option charges for one order (discount broker)."""
    turnover = price * qty
    brokerage = 20.0
    stt = 0.0015 * turnover if side == "SELL" else 0.0         # 0.15% on sell premium (since 1-Apr-2026)
    txn = 0.0003503 * turnover                                  # NSE transaction charge
    sebi = turnover * 10 / 1e7
    stamp = 0.00003 * turnover if side == "BUY" else 0.0
    gst = 0.18 * (brokerage + txn + sebi)
    return round(brokerage + stt + txn + sebi + stamp + gst, 2)


class Paper:
    def __init__(self, path=config.DB_PATH):
        self.lock = threading.RLock()
        self.db = sqlite3.connect(str(path), check_same_thread=False)
        self.db.row_factory = sqlite3.Row
        self.db.executescript(SCHEMA)
        self.condor_open_pnl = 0.0
        self.fh_marks = {}                         # live net price of first-hour positions
        if self.get("capital") is None:
            self.set("capital", config.PAPER_CAPITAL)
            self.set("start", config.PAPER_START)
            self.set("created", now_s())

    # ── key/value ──
    def get(self, k, default=None):
        r = self.db.execute("SELECT v FROM account WHERE k=?", (k,)).fetchone()
        return r["v"] if r else default

    def set(self, k, v):
        with self.lock:
            self.db.execute("INSERT OR REPLACE INTO account VALUES (?,?)", (k, str(v)))
            self.db.commit()

    def q(self, sql, args=()):
        with self.lock:
            return [dict(r) for r in self.db.execute(sql, args).fetchall()]

    def x(self, sql, args=()):
        with self.lock:
            cur = self.db.execute(sql, args)
            self.db.commit()
            return cur.lastrowid

    # ── logging ──
    def log(self, msg, level="INFO"):
        print(f"[{now_s()}] [{level}] {msg}", flush=True)
        self.x("INSERT INTO events VALUES (?,?,?)", (now_s(), level, msg))

    def log_signal(self, symbol, candle, verdict, decision, reason, features):
        self.x("INSERT INTO signals (ts,symbol,candle,action,side,confidence,decision,reason,features) "
               "VALUES (?,?,?,?,?,?,?,?,?)",
               (now_s(), symbol, candle, verdict["action"], verdict["side"], verdict["confidence"],
                decision, reason, json.dumps(features)))

    # ── money ──
    @property
    def start_capital(self):
        return float(self.get("capital", config.PAPER_CAPITAL))

    def realized(self):
        r = self.q("SELECT COALESCE(SUM(net_pnl),0) p FROM trades WHERE status='CLOSED'")[0]["p"]
        # partial bookings on still-open trades are realized too
        r2 = self.q("SELECT COALESCE(SUM(net_pnl),0) p FROM trades WHERE status='OPEN'")[0]["p"]
        r3 = self.q("SELECT COALESCE(SUM(net_pnl),0) p FROM condors WHERE status='CLOSED'")[0]["p"]
        return float(r) + float(r2) + float(r3)

    def open_trades(self):
        return self.q("SELECT * FROM trades WHERE status='OPEN' ORDER BY id")

    def cash(self):
        locked = sum(t["entry_price"] * t["qty_open"] + (config.SPREAD_MARGIN if '"q": -1' in (t["features"] or "") else 0)
                     for t in self.open_trades())
        locked += sum(c["margin"] for c in self.q("SELECT margin FROM condors WHERE status='OPEN'"))
        return self.start_capital + self.realized() - locked

    def equity(self, marks=None):
        """marks: {trade_id: current option price}"""
        marks = {**(marks or {}), **self.fh_marks}
        val = self.start_capital + self.realized()
        open_pnl = 0.0
        for t in self.open_trades():
            px = marks.get(t["id"], t["entry_price"])
            open_pnl += (px - t["entry_price"]) * t["qty_open"]
        open_pnl += self.condor_open_pnl           # set by the condor manager (live mark of the open condor)
        return val + open_pnl, open_pnl

    # ── trading ──
    def open_trade(self, symbol, side, opt, lots, lot_size, fill_price, spot, plan, confidence, features, signal_time, ch=None):
        qty = lots * lot_size
        ch = charges(fill_price, qty, "BUY") if ch is None else ch
        tid = self.x(
            "INSERT INTO trades (symbol,side,kind,strike,expiry,lot_size,lots,qty_open,signal_time,entry_time,"
            "entry_spot,entry_price,spot_sl,spot_t1,spot_target,risk_pts,status,charges,net_pnl,confidence,features)"
            " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (symbol, side, opt["kind"], opt["strike"], opt["expiry"], lot_size, lots, qty, signal_time, now_s(),
             spot, fill_price, plan["sl"], plan["t1"], plan["target"], plan["risk_pts"], "OPEN", ch, -ch,
             confidence, json.dumps(features)))
        self.x("INSERT INTO fills (trade_id,ts,action,qty,price,spot,charges,note) VALUES (?,?,?,?,?,?,?,?)",
               (tid, now_s(), "BUY", qty, fill_price, spot, ch, "entry"))
        return tid

    def sell(self, t, qty, price, spot, reason, close=False, ch=None):
        ch = charges(price, qty, "SELL") if ch is None else ch
        gross = (price - t["entry_price"]) * qty
        self.x("INSERT INTO fills (trade_id,ts,action,qty,price,spot,charges,note) VALUES (?,?,?,?,?,?,?,?)",
               (t["id"], now_s(), "SELL", qty, price, spot, ch, reason))
        new_open = t["qty_open"] - qty
        sells = self.q("SELECT qty, price FROM fills WHERE trade_id=? AND action='SELL'", (t["id"],))
        sold = sum(s["qty"] for s in sells)
        avg_exit = sum(s["qty"] * s["price"] for s in sells) / sold if sold else None
        status = "CLOSED" if close or new_open <= 0 else "OPEN"
        self.x("UPDATE trades SET qty_open=?, gross_pnl=gross_pnl+?, charges=charges+?, net_pnl=net_pnl+?-?, "
               "avg_exit_price=?, status=?, exit_time=CASE WHEN ?='CLOSED' THEN ? ELSE exit_time END, "
               "exit_reason=CASE WHEN ?='CLOSED' THEN ? ELSE exit_reason END WHERE id=?",
               (max(new_open, 0), gross, ch, gross, ch, avg_exit, status, status, now_s(), status, reason, t["id"]))
        return gross - ch

    def update_trade(self, tid, **kw):
        cols = ", ".join(f"{k}=?" for k in kw)
        self.x(f"UPDATE trades SET {cols} WHERE id=?", (*kw.values(), tid))

    def snapshot_equity(self, marks=None):
        eq, op = self.equity(marks)
        self.x("INSERT INTO equity VALUES (?,?,?,?)", (now_s(), round(eq, 2), round(self.cash(), 2), round(op, 2)))

    # ── reports ──
    def stats(self, since=None, marks=None):
        where, args = "status='CLOSED'", []
        if since:
            where += " AND entry_time >= ?"
            args.append(since)
        closed = self.q(f"SELECT * FROM trades WHERE {where} ORDER BY id", args)
        wins = [t for t in closed if t["net_pnl"] > 0]
        losses = [t for t in closed if t["net_pnl"] <= 0]
        gp = sum(t["net_pnl"] for t in wins)
        gl = -sum(t["net_pnl"] for t in losses)
        eq, op = self.equity(marks)
        # max drawdown from equity curve
        curve = [r["equity"] for r in self.q("SELECT equity FROM equity ORDER BY ts")]
        peak, mdd = self.start_capital, 0.0
        for v in curve:
            peak = max(peak, v)
            mdd = max(mdd, (peak - v) / peak * 100 if peak else 0)
        net = sum(t["net_pnl"] for t in closed)
        return {
            "start_capital": self.start_capital, "equity": round(eq, 2), "cash": round(self.cash(), 2),
            "open_pnl": round(op, 2), "net_pnl": round(net, 2),
            "return_pct": round((eq / self.start_capital - 1) * 100, 2),
            "trades": len(closed), "wins": len(wins), "losses": len(losses),
            "win_rate": round(len(wins) / len(closed) * 100, 1) if closed else 0,
            "avg_win": round(gp / len(wins), 2) if wins else 0,
            "avg_loss": round(-gl / len(losses), 2) if losses else 0,
            "profit_factor": round(gp / gl, 2) if gl else (None if not gp else 99),
            "best": round(max((t["net_pnl"] for t in closed), default=0), 2),
            "worst": round(min((t["net_pnl"] for t in closed), default=0), 2),
            "charges": round(sum(t["charges"] for t in closed), 2),
            "max_drawdown_pct": round(mdd, 2),
            "open_positions": len(self.open_trades()),
        }

    def today_str(self):
        return datetime.now(IST).strftime("%Y-%m-%d")

    def trades_today(self):
        return self.q("SELECT * FROM trades WHERE entry_time >= ?", (self.today_str(),))

    def pnl_today(self):
        rows = self.trades_today()
        return sum(t["net_pnl"] for t in rows)

    def daily_breakdown(self):
        return self.q("SELECT substr(entry_time,1,10) day, COUNT(*) trades, "
                      "SUM(CASE WHEN net_pnl>0 THEN 1 ELSE 0 END) wins, ROUND(SUM(net_pnl),2) net_pnl, "
                      "ROUND(SUM(charges),2) charges FROM trades WHERE status='CLOSED' GROUP BY day ORDER BY day")

    def export_csv(self, table="trades"):
        assert table in ("trades", "fills", "signals", "events", "equity", "condors")
        rows = self.q(f"SELECT * FROM {table} ORDER BY rowid")
        buf = io.StringIO()
        if rows:
            w = csv.DictWriter(buf, fieldnames=list(rows[0].keys()))
            w.writeheader()
            w.writerows(rows)
        return buf.getvalue()

    def reset(self, capital=None):
        """Wipe all paper records (used only on explicit request)."""
        with self.lock:
            for t in ("trades", "fills", "signals", "equity", "events", "account", "condors"):
                self.db.execute(f"DELETE FROM {t}")
            self.db.commit()
        self.set("capital", capital or config.PAPER_CAPITAL)
        self.set("start", config.PAPER_START)
        self.set("created", now_s())

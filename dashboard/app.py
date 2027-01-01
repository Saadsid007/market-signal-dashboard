"""
Options Signal Board - web server + paper trading bot in one process.

    python app.py      -> dashboard at http://127.0.0.1:8050, bot runs in the background
"""
import math
import os
import time
import threading
import traceback
from functools import wraps

from flask import Flask, Response, jsonify, request, send_from_directory

if os.getenv("RENDER"):
    # Retired host (the bot runs on GitHub Actions). Only answer health checks: no trading, no Telegram, no backups.
    # Without this, a revived copy trades a second account and overwrites the real records (1-Jan-2027).
    from http.server import BaseHTTPRequestHandler, HTTPServer

    class _Retired(BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(200)
            self.end_headers()
            self.wfile.write(b'{"ok": true, "status": "retired - the bot runs elsewhere"}')

        def log_message(self, *a):
            pass
    print("[app] retired host - not starting the bot")
    HTTPServer(("0.0.0.0", int(os.getenv("PORT", "8050"))), _Retired).serve_forever()

import config
import backup
import keepalive

# On a fresh cloud container, bring back the records BEFORE the trader opens the database.
backup.restore_if_empty()

import engine  # noqa: E402
from news import brain  # noqa: E402
from telegram_bot import tg  # noqa: E402
from trader import trader  # noqa: E402

HERE = os.path.dirname(os.path.abspath(__file__))
app = Flask(__name__, static_folder=os.path.join(HERE, "static"))


def _clean(o):
    """NaN/inf -> None so the JSON is valid."""
    if isinstance(o, float):
        return None if math.isnan(o) or math.isinf(o) else o
    if isinstance(o, dict):
        return {k: _clean(v) for k, v in o.items()}
    if isinstance(o, (list, tuple)):
        return [_clean(v) for v in o]
    if hasattr(o, "item"):  # numpy scalars
        return _clean(o.item())
    return o


def protected(fn):
    """Optional password (set DASHBOARD_PASSWORD when the dashboard is online)."""
    @wraps(fn)
    def wrap(*a, **kw):
        if config.DASHBOARD_PASSWORD:
            auth = request.authorization
            if not auth or auth.password != config.DASHBOARD_PASSWORD:
                return Response("Login required", 401, {"WWW-Authenticate": 'Basic realm="Signal Board"'})
        return fn(*a, **kw)
    return wrap


@app.get("/health")
def health():
    # used by uptime pingers to keep free hosts awake
    return {"ok": True, "status": trader.status, "last_tick": trader.last_tick}


@app.get("/")
@protected
def index():
    return send_from_directory(app.static_folder, "index.html")


@app.get("/api/analysis")
@protected
def analysis():
    symbol = request.args.get("symbol", "NIFTY")
    tf = request.args.get("tf", "5m")
    if tf not in engine.TF_MIN:
        tf = "5m"
    try:
        return jsonify(_clean(engine.analyze(symbol, tf, news=brain.get())))
    except Exception as e:
        traceback.print_exc()
        return jsonify({"error": str(e)}), 500


@app.get("/api/paper")
@protected
def paper_summary():
    p = trader.paper
    return jsonify(_clean({
        **trader.summary(),
        "trades": p.q("SELECT * FROM trades ORDER BY id DESC LIMIT 200"),
        "daily": p.daily_breakdown(),
        "equity_curve": p.q("SELECT ts, equity FROM equity ORDER BY ts"),
        "signals": p.q("SELECT id, ts, symbol, candle, action, side, confidence, decision, reason "
                       "FROM signals ORDER BY id DESC LIMIT 100"),
        "events": p.q("SELECT * FROM events ORDER BY rowid DESC LIMIT 100"),
    }))


@app.post("/api/paper/close/<int:tid>")
@protected
def close_trade(tid):
    if request.headers.get("X-Requested-With") != "board":      # blocks cross-site form posts
        return {"ok": False, "error": "bad request"}, 400
    done = trader.close_manual(tid)
    return {"ok": bool(done), "closed": done}


@app.post("/api/paper/cancel/<sym>")
@protected
def cancel_order(sym):
    if request.headers.get("X-Requested-With") != "board":
        return {"ok": False, "error": "bad request"}, 400
    done = trader.cancel_manual(sym.upper())
    return {"ok": bool(done), "cancelled": done}


@app.get("/api/paper/export/<table>.csv")
@protected
def export(table):
    try:
        data = trader.paper.export_csv(table)
    except AssertionError:
        return "unknown table", 404
    return Response(data, mimetype="text/csv",
                    headers={"Content-Disposition": f"attachment; filename=paper_{table}.csv"})


@app.get("/api/news")
@protected
def news_view():
    if request.args.get("refresh") == "1":
        brain.refresh(force=True)
    return jsonify(brain.get())


@app.get("/api/ml")
@protected
def ml_view():
    import ml
    return jsonify(_clean(ml.info() or {}))


def _on_shutdown(signum, frame):
    # Render sends SIGTERM before restarting/redeploying - save records first
    print("[app] shutdown signal - backing up records")
    backup.backup("shutdown")
    os._exit(0)


def start_run_limit():
    """For hosts with a job time limit (GitHub Actions: 6 h). RUN_MAX_MIN stops the bot cleanly after N minutes;
    RUN_STOP_AT (HH:MM IST) stops it at a fixed time. Records are backed up to Telegram before exiting, and the next
    run restores them, so a chain of runs behaves like one long run."""
    max_min = float(os.getenv("RUN_MAX_MIN", "0") or 0)
    stop_at = os.getenv("RUN_STOP_AT", "").strip()
    if not max_min and not stop_at:
        return
    t0 = time.time()

    def loop():
        from engine import now_ist
        while True:
            time.sleep(20)
            n = now_ist()
            over = max_min and (time.time() - t0) / 60 >= max_min
            # hand over before the first possible entry (10:15), so no run has to end while a trade is open
            hand = os.getenv("RUN_HANDOFF_AT", "").strip()
            late = f"{int(hand[:2]) * 60 + int(hand[3:]) + 9}" if hand else "0"
            if hand and int(hand[:2]) * 60 + int(hand[3:]) <= n.hour * 60 + n.minute < int(late) and time.time() - t0 > 900 and max_min:
                over = True
            stop_now = stop_at and n.strftime("%H:%M") >= stop_at
            if over or stop_now:
                print(f"[app] run limit reached ({'time limit' if over else 'stop time ' + stop_at}) - backing up and exiting")
                backup.backup("end of run")
                os._exit(0)
    threading.Thread(target=loop, daemon=True, name="run-limit").start()
    print(f"[app] run limit: max {max_min or '-'} min, stop at {stop_at or '-'} IST")


def start_bot():
    start_run_limit()
    tg.start()
    keepalive.start()
    backup.start_schedule()
    try:
        import signal
        signal.signal(signal.SIGTERM, _on_shutdown)
    except Exception:
        pass
    if config.PAPER_ENABLED:
        threading.Thread(target=trader.run, daemon=True, name="trader").start()


if __name__ == "__main__":
    start_bot()
    print(f"Options Signal Board -> http://{config.HOST}:{config.PORT}")
    try:
        from waitress import serve
        serve(app, host=config.HOST, port=config.PORT, threads=8)
    except ImportError:
        app.run(host=config.HOST, port=config.PORT, debug=False, threaded=True, use_reloader=False)

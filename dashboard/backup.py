"""
Backup + restore of all bot records through Telegram (for hosts without a permanent disk).

What is saved (one zip):
  paper_trading.db  - every trade, fill, signal, equity point, log
  ml_dataset.csv    - ML training memory
  ml_model.json     - trained ML model
  ai_memory.json    - Gemini's past calls

How
  * The zip is sent to your Telegram chat once and PINNED. Later backups replace the
    file inside that same pinned message (no chat spam).
  * On start-up, if the data folder is empty (fresh Render container), the bot downloads
    the pinned zip and restores everything before it starts trading.

Enabled automatically on Render (env RENDER is set) or with BACKUP_TO_TELEGRAM=1.
"""
from __future__ import annotations

import io
import json
import os
import sqlite3
import threading
import time
import zipfile
from datetime import datetime

import requests

import config
from engine import IST

FILES = ["ml_dataset.csv", "ml_model.json", "ml_model.pkl", "ai_memory.json"]
API = f"https://api.telegram.org/bot{config.BOT_TOKEN}"
_lock = threading.Lock()
_last = 0.0
_http = requests.Session()


def _call(method, tries=6, timeout=30, **kw):
    """Telegram API call that survives dropped connections and rate limits. Returns the JSON answer."""
    err = None
    for k in range(tries):
        try:
            x = _http.post(f"{API}/{method}", timeout=timeout, **kw).json()
            if x.get("error_code") == 429:
                time.sleep(x.get("parameters", {}).get("retry_after", 3) + 1)
                continue
            return x
        except Exception as e:
            err = e
            time.sleep(min(20, 2 * (k + 1)))
    raise RuntimeError(f"Telegram {method} failed {tries} times: {type(err).__name__}")


def _trade_count(path):
    try:
        c = sqlite3.connect(str(path))
        n = c.execute("SELECT (SELECT COUNT(*) FROM trades) + (SELECT COUNT(*) FROM signals)").fetchone()[0]
        c.close()
        return n
    except Exception:
        return 0


def enabled():
    flag = os.getenv("BACKUP_TO_TELEGRAM")
    if flag is not None:
        return flag == "1" and bool(config.BOT_TOKEN and config.CHAT_IDS)
    return bool(os.getenv("RENDER")) and bool(config.BOT_TOKEN and config.CHAT_IDS)


def chat_id():
    return os.getenv("BACKUP_CHAT_ID") or (config.CHAT_IDS[0] if config.CHAT_IDS else None)


def _zip_bytes():
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        db = config.DB_PATH
        if db.exists():
            # consistent copy of a live SQLite database
            tmp = config.DATA_DIR / "_backup.db"
            src = sqlite3.connect(str(db))
            dst = sqlite3.connect(str(tmp))
            with dst:
                src.backup(dst)
            src.close(); dst.close()
            z.write(tmp, "paper_trading.db")
            tmp.unlink(missing_ok=True)
        for f in FILES:
            p = config.DATA_DIR / f
            if p.exists():
                z.write(p, f)
    return buf.getvalue()


def _state():
    try:
        return json.loads((config.DATA_DIR / "_backup_msg.json").read_text())
    except Exception:
        return {}


def _save_state(**kw):
    (config.DATA_DIR / "_backup_msg.json").write_text(json.dumps({**_state(), **kw}))


def _caption(reason):
    return (f"🗄 Bot records backup - {datetime.now(IST).strftime('%Y-%m-%d %H:%M:%S')} IST ({reason}). "
            "Keep this message pinned - the bot restores from it after restarts.")


def _send_new(data, name, caption):
    return _call("sendDocument", timeout=90, data={"chat_id": chat_id(), "caption": caption, "disable_notification": True},
                 files={"document": (name, data, "application/zip")})


def backup(reason="scheduled", min_gap_sec=0, archive=False):
    """Upload the records. Only ever replaces the message these records were restored from (or created), and never
    replaces a fuller record with a smaller one. archive=True also sends a separate dated copy that is never edited."""
    global _last
    if not enabled() or time.time() - _last < min_gap_sec:
        return False
    with _lock:
        try:
            data, size = _zip_bytes(), _trade_count(config.DB_PATH)
            name = f"signal_board_backup_{datetime.now(IST).strftime('%Y%m%d_%H%M')}.zip"
            st, cid, ok = _state(), chat_id(), False
            msg_id = st.get("message_id")
            if msg_id and size < st.get("size", 0):
                print(f"[backup] NOT overwriting: records shrank from {st['size']} to {size} rows - saving separately")
                msg_id = None
            if msg_id:
                r = _call("editMessageMedia", timeout=90, data={"chat_id": cid, "message_id": msg_id, "media": json.dumps(
                    {"type": "document", "media": "attach://f", "caption": _caption(reason)})},
                    files={"f": (name, data, "application/zip")})
                ok = r.get("ok") or "not modified" in str(r.get("description", ""))
            if not ok:
                r = _send_new(data, name, _caption(reason))
                if not r.get("ok"):
                    print("[backup] upload failed:", r.get("description"))
                    return False
                msg_id = r["result"]["message_id"]
                _call("pinChatMessage", data={"chat_id": cid, "message_id": msg_id, "disable_notification": True})
            _save_state(message_id=msg_id, size=size)
            _last = time.time()
            if archive:
                _send_new(data, name.replace("signal_board_backup", "archive"), f"🗃 Daily archive {datetime.now(IST).strftime('%d-%b-%Y')} - keep")
            print(f"[backup] saved ({len(data) // 1024} KB, {reason})")
            return True
        except Exception as e:
            print("[backup] error:", type(e).__name__, str(e).replace(config.BOT_TOKEN, "***")[:150])
            return False


def _open_message(mid):
    """The backup message with its file, or None. Editing its caption makes Telegram return the whole message."""
    x = _call("editMessageCaption", data={"chat_id": chat_id(), "message_id": mid, "caption": _caption("loading after a restart")})
    doc = (x.get("result") or {}).get("document") if x.get("ok") else None
    return x["result"] if doc and doc.get("file_name", "").startswith("signal_board_backup") else None


def find_backup_message(max_back=4000):
    """The newest backup message: the known id first, then the pin, then a walk back through the chat."""
    known = os.getenv("BACKUP_MESSAGE_ID", "").strip()
    pinned = (_call("getChat", data={"chat_id": chat_id()}).get("result", {}).get("pinned_message") or {}).get("message_id")
    tried = [int(m) for m in (known, pinned) if m]
    for mid in tried:
        m = _open_message(mid)
        if m:
            return m
    # only if the usual message is gone: a silent notice gives the newest message id to search back from
    top = _call("sendMessage", data={"chat_id": chat_id(), "text": "🔧 Searching for the records backup...",
                                     "disable_notification": True})["result"]["message_id"]
    for mid in [m for m in range(top - 1, max(0, top - max_back), -1) if m not in tried]:
        m = _open_message(mid)
        if m:
            return m
    return None


def restore_if_empty():
    """On a fresh container: load the records before anything else starts.
    With RESTORE_REQUIRED=1 the program exits rather than ever trading on an empty account."""
    if not enabled() or (config.DB_PATH.exists() and _trade_count(config.DB_PATH)):
        return False
    required, why = os.getenv("RESTORE_REQUIRED") == "1", ""
    for attempt in range(5 if required else 2):
        try:
            m = find_backup_message()
            if not m:
                why = "no backup message found"
                break
            path = _call("getFile", data={"file_id": m["document"]["file_id"]})["result"]["file_path"]
            blob = _http.get(f"https://api.telegram.org/file/bot{config.BOT_TOKEN}/{path}", timeout=90).content
            with zipfile.ZipFile(io.BytesIO(blob)) as z:
                if z.testzip() or "paper_trading.db" not in z.namelist():
                    raise RuntimeError("backup file is damaged")
                for n in z.namelist():
                    if n == "paper_trading.db" or n in FILES:
                        (config.DATA_DIR / n).write_bytes(z.read(n))
            _save_state(message_id=m["message_id"], size=_trade_count(config.DB_PATH))
            print(f"[backup] restored {m['document']['file_name']} from message {m['message_id']} ({_state()['size']} rows)")
            return True
        except Exception as e:
            why = f"{type(e).__name__}: {str(e).replace(config.BOT_TOKEN, '***')[:120]}"
            print(f"[backup] restore attempt {attempt + 1} failed: {why}")
            time.sleep(15 * (attempt + 1))
    if required:
        print("[backup] records could not be loaded - stopping instead of starting an empty account")
        try:
            _call("sendMessage", tries=2, data={"chat_id": chat_id(), "text":
                  f"⚠️ Bot could not load its records ({why}). It is NOT trading and will retry in a few minutes. Your records are not changed."})
        except Exception:
            pass
        os._exit(1)
    print("[backup] no backup loaded - starting fresh:", why)
    return False


def start_schedule(every_sec=1800):
    """Background backups every 30 minutes (only uploads if enabled)."""
    if not enabled():
        return

    def loop():
        while True:
            time.sleep(every_sec)
            backup("every 30 min")
    threading.Thread(target=loop, daemon=True, name="backup").start()

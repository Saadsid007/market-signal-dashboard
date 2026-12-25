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


def backup(reason="scheduled", min_gap_sec=0):
    """Upload the records. Returns True on success."""
    global _last
    if not enabled():
        return False
    if time.time() - _last < min_gap_sec:
        return False
    with _lock:
        try:
            data = _zip_bytes()
            stamp = datetime.now(IST).strftime("%Y-%m-%d %H:%M:%S")
            name = f"signal_board_backup_{datetime.now(IST).strftime('%Y%m%d_%H%M')}.zip"
            caption = f"🗄 Bot records backup - {stamp} IST ({reason}). Keep this message pinned - the bot restores from it after restarts."
            cid = chat_id()
            state_file = config.DATA_DIR / "_backup_msg.json"
            msg_id = None
            try:
                msg_id = json.loads(state_file.read_text())["message_id"]
            except Exception:
                pinned = (requests.get(f"{API}/getChat", params={"chat_id": cid}, timeout=20).json()
                          .get("result", {}).get("pinned_message") or {})
                if (pinned.get("document") or {}).get("file_name", "").startswith("signal_board_backup"):
                    msg_id = pinned["message_id"]
                else:
                    found = find_backup_message(cid)
                    msg_id = found["message_id"] if found else None
            ok = False
            if msg_id:
                # replace the file inside the existing pinned message
                r = requests.post(f"{API}/editMessageMedia", timeout=60,
                                  data={"chat_id": cid, "message_id": msg_id,
                                        "media": json.dumps({"type": "document", "media": "attach://f",
                                                             "caption": caption})},
                                  files={"f": (name, data, "application/zip")}).json()
                ok = r.get("ok") or "not modified" in str(r.get("description", ""))
                if ok:
                    # make sure it is STILL pinned (on 15-Dec it had been unpinned; restore needs the pin)
                    pinned = (requests.get(f"{API}/getChat", params={"chat_id": cid}, timeout=20).json()
                              .get("result", {}).get("pinned_message") or {})
                    if pinned.get("message_id") != msg_id:
                        requests.post(f"{API}/pinChatMessage", timeout=20,
                                      data={"chat_id": cid, "message_id": msg_id, "disable_notification": True})
                        print("[backup] backup message was not pinned - pinned it again")
            if not ok:
                r = requests.post(f"{API}/sendDocument", timeout=60,
                                  data={"chat_id": cid, "caption": caption, "disable_notification": True},
                                  files={"document": (name, data, "application/zip")}).json()
                if not r.get("ok"):
                    print("[backup] upload failed:", r.get("description"))
                    return False
                msg_id = r["result"]["message_id"]
                requests.post(f"{API}/pinChatMessage", timeout=20,
                              data={"chat_id": cid, "message_id": msg_id, "disable_notification": True})
            state_file.write_text(json.dumps({"message_id": msg_id}))
            _last = time.time()
            print(f"[backup] saved ({len(data) // 1024} KB, {reason})")
            return True
        except Exception as e:
            print("[backup] error:", e)
            return False


def find_backup_message(cid, max_back=4000):
    """Find the bot's backup message without relying on the pin.
    Sends one short notice to learn the newest message id, then walks back through older ids. Editing the caption
    of the backup message returns it (with its file); every other message just returns an error."""
    try:
        http = requests.Session()
        r = http.post(f"{API}/sendMessage", timeout=20, data={
            "chat_id": cid, "text": "🔧 Bot restarted - loading the records backup...", "disable_notification": True}).json()
        top = r["result"]["message_id"]
        # a new caption each time (with the time), otherwise Telegram answers "not modified" without the message
        cap = (f"🗄 Bot records backup (found {datetime.now(IST).strftime('%Y-%m-%d %H:%M:%S')} IST). "
               "Keep this message pinned - the bot restores from it after restarts.")
        for mid in range(top - 1, max(0, top - max_back), -1):
            x = http.post(f"{API}/editMessageCaption", timeout=20,
                          data={"chat_id": cid, "message_id": mid, "caption": cap}).json()
            if x.get("ok") and (x["result"].get("document") or {}).get("file_name", "").startswith("signal_board_backup"):
                requests.post(f"{API}/pinChatMessage", timeout=20,
                              data={"chat_id": cid, "message_id": mid, "disable_notification": True})
                print(f"[backup] found backup message {mid} without the pin")
                return x["result"]
            if x.get("error_code") == 429:
                time.sleep(x.get("parameters", {}).get("retry_after", 2) + 0.5)
    except Exception as e:
        print("[backup] search failed:", e)
    return None


def restore_if_empty():
    """On a fresh container: download the pinned backup and unpack it."""
    if not enabled():
        return False
    if config.DB_PATH.exists():
        try:   # an empty records file (fresh start after a lost pin) may still be replaced by a pinned backup
            n = sqlite3.connect(str(config.DB_PATH)).execute("SELECT COUNT(*) FROM trades").fetchone()[0]
        except Exception:
            n = 0
        if n:
            return False
    try:
        cid = chat_id()
        pinned = (requests.get(f"{API}/getChat", params={"chat_id": cid}, timeout=20).json()
                  .get("result", {}).get("pinned_message") or {})
        doc = pinned.get("document") or {}
        if not doc.get("file_name", "").startswith("signal_board_backup"):
            found = find_backup_message(cid)          # pin not visible (happened 15/16-Dec): search for it
            if found:
                pinned, doc = found, found["document"]
        if not doc.get("file_name", "").startswith("signal_board_backup"):
            print("[backup] no pinned backup found - starting fresh")
            try:
                requests.post(f"{API}/sendMessage", timeout=20, data={"chat_id": cid, "text":
                    "⚠️ Bot restarted but found NO pinned backup, so it started with empty records. "
                    "If the latest 'Bot records backup' file is still in this chat, pin it and restart the service on Render - it will load it."})
            except Exception:
                pass
            return False
        path = requests.get(f"{API}/getFile", params={"file_id": doc["file_id"]}, timeout=20).json()["result"]["file_path"]
        blob = requests.get(f"https://api.telegram.org/file/bot{config.BOT_TOKEN}/{path}", timeout=60).content
        with zipfile.ZipFile(io.BytesIO(blob)) as z:
            for n in z.namelist():
                if n == "paper_trading.db" or n in FILES:
                    (config.DATA_DIR / n).write_bytes(z.read(n))
        (config.DATA_DIR / "_backup_msg.json").write_text(json.dumps({"message_id": pinned["message_id"]}))
        print(f"[backup] restored records from pinned backup ({doc.get('file_name')})")
        return True
    except Exception as e:
        print("[backup] restore failed:", e)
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

"""
Telegram alerts + simple commands.

Alerts: bot start, new signal, entry filled, T1 booked, exit, daily report, weekly report.
Commands (only from the chat IDs in .env):
  /status  account + open positions
  /today   today's trades and P&L
  /week    weekly report
  /open    open positions with live P&L
  /signal NIFTY   current signal for a symbol
  /news    latest news / AI view
  /help
"""
from __future__ import annotations

import html
import threading
import time

import requests

import config


class Telegram:
    def __init__(self):
        self.token = config.BOT_TOKEN
        self.chats = config.CHAT_IDS
        self.enabled = bool(self.token and self.chats)
        self.handlers = {}
        self.offset = None
        self.q = []
        self.lock = threading.Lock()

    def send(self, text):
        """Queue a message (sent by a background thread so trading never waits on Telegram)."""
        if not self.enabled:
            return
        with self.lock:
            self.q.append(text)

    def _deliver(self, text, chat=None):
        for cid in ([chat] if chat else self.chats):
            for attempt in range(8):
                try:
                    r = requests.post(f"https://api.telegram.org/bot{self.token}/sendMessage",
                                      json={"chat_id": cid, "text": text[:4000], "parse_mode": "HTML",
                                            "disable_web_page_preview": True}, timeout=15)
                    if r.status_code == 200:
                        break
                    if r.status_code == 429:
                        time.sleep(int(r.json().get("parameters", {}).get("retry_after", 3)))
                    else:
                        print("[telegram]", r.status_code, r.text[:200])
                        break
                except Exception as e:
                    print("[telegram] send error", type(e).__name__)
                    time.sleep(min(30, 2 * (attempt + 1)))

    def on(self, cmd, fn):
        self.handlers[cmd] = fn

    def _sender_loop(self):
        while True:
            with self.lock:
                batch, self.q = self.q, []
            for m in batch:
                self._deliver(m)
            time.sleep(0.5)

    def _poll_loop(self):
        while True:
            try:
                r = requests.get(f"https://api.telegram.org/bot{self.token}/getUpdates",
                                 params={"timeout": 30, "offset": self.offset}, timeout=40).json()
                for u in r.get("result", []):
                    self.offset = u["update_id"] + 1
                    msg = u.get("message") or {}
                    chat = str((msg.get("chat") or {}).get("id", ""))
                    text = (msg.get("text") or "").strip()
                    if chat not in self.chats or not text.startswith("/"):
                        continue
                    parts = text.split()
                    cmd = parts[0][1:].split("@")[0].lower()
                    fn = self.handlers.get(cmd) or self.handlers.get("help")
                    try:
                        reply = fn(parts[1:]) if fn else "Unknown command"
                    except Exception as e:
                        reply = f"Error: {html.escape(str(e))}"
                    self._deliver(reply, chat)
            except Exception:
                time.sleep(5)

    def set_commands(self):
        """Register the slash-command menu so it shows when the user types '/' (persists even when offline)."""
        cmds = [
            {"command": "status", "description": "Account, equity & open trades"},
            {"command": "today", "description": "Today's trades and P&L"},
            {"command": "week", "description": "This week's report"},
            {"command": "signal", "description": "Current NIFTY signal (/signal NIFTY)"},
            {"command": "condor", "description": "Weekly iron condor status"},
            {"command": "news", "description": "News & AI market view"},
            {"command": "close", "description": "Close a trade (/close 3 or /close all)"},
            {"command": "help", "description": "Show all commands"},
        ]
        try:
            requests.post(f"https://api.telegram.org/bot{self.token}/setMyCommands",
                          json={"commands": cmds}, timeout=15)
        except Exception as e:
            print(f"[telegram] set_commands failed: {e}")

    def start(self):
        if not self.enabled:
            print("[telegram] disabled - set BOT_TOKEN and CHAT_ID(S) in .env")
            return
        self.set_commands()
        threading.Thread(target=self._sender_loop, daemon=True, name="tg-send").start()
        threading.Thread(target=self._poll_loop, daemon=True, name="tg-poll").start()


tg = Telegram()


def rs(v):
    if v is None:
        return "-"
    return f"{'-' if v < 0 else ''}Rs {abs(v):,.0f}"

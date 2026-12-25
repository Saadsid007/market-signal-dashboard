"""
Keep free hosts (Render) awake.

Render's free web services sleep after 15 minutes without incoming HTTP traffic, and a
sleeping app cannot wake itself. So:
  * this thread calls the app's own public /health URL every few minutes (keeps it awake while running)
  * it also pings partner services (default: the COSEC bot), and the COSEC bot pings this app back.
    If Render ever stops one of them, the other wakes it within ~4 minutes.
Partner URLs: env PARTNER_URLS (comma-separated).
"""
import os
import threading
import time

import requests

PARTNERS = [u.strip() for u in os.getenv(
    "PARTNER_URLS", "https://cosec-telegram-bot.onrender.com/").split(",") if u.strip()]


def public_url():
    # Render sets RENDER_EXTERNAL_URL automatically; PUBLIC_URL lets you set it on other hosts
    return (os.getenv("PUBLIC_URL") or os.getenv("RENDER_EXTERNAL_URL") or "").rstrip("/")


def start(interval_sec=None):
    url = public_url()
    if not url:
        print("[keepalive] no public URL (local run) - self-ping off")
        return
    interval = int(interval_sec or os.getenv("KEEPALIVE_SEC", "240"))
    targets = [f"{url}/health"] + PARTNERS

    def loop():
        time.sleep(30)
        while True:
            for t in targets:
                try:
                    r = requests.get(t, timeout=90, headers={"User-Agent": "keepalive"})
                    if r.status_code != 200:
                        print(f"[keepalive] {t} -> {r.status_code}")
                except Exception as e:
                    print(f"[keepalive] ping {t} failed: {e}")
            time.sleep(interval)

    threading.Thread(target=loop, daemon=True, name="keepalive").start()
    print(f"[keepalive] pinging {', '.join(targets)} every {interval}s")

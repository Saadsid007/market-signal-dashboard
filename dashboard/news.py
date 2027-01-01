"""
News + AI layer.

* Pulls market headlines from free RSS feeds every few minutes.
* If GEMINI_API_KEY is set, asks Gemini to rate market sentiment and flag
  high-risk events. Otherwise falls back to a simple keyword scorer.

Output (used by the signal engine and the paper trader):
    {"score": -1..1, "bias": BULLISH/BEARISH/NEUTRAL, "risk": LOW/MEDIUM/HIGH,
     "block_new_trades": bool, "summary": str, "events": [...], "headlines": [...],
     "source": "gemini" | "keywords"}
"""
from __future__ import annotations

import json
import os
import re
import threading
import time
import xml.etree.ElementTree as ET
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime

import requests

import config
from engine import IST, UA

MEMORY_FILE = config.DATA_DIR / "ai_memory.json"

FEEDS = [
    "https://news.google.com/rss/search?q=nifty+OR+sensex+OR+%22stock+market%22+india+when:1d&hl=en-IN&gl=IN&ceid=IN:en",
    "https://news.google.com/rss/search?q=RBI+OR+inflation+OR+FII+OR+%22US+Fed%22+when:1d&hl=en-IN&gl=IN&ceid=IN:en",
    "https://economictimes.indiatimes.com/markets/rssfeeds/1977021501.cms",
    "https://www.moneycontrol.com/rss/marketreports.xml",
]

# first model that answers wins; tested working on the free tier (Nov 2026)
# Free-tier limits (checked 01-Dec-2026): 3.5/3.1 Flash Lite = 15 per min, 500 per day each.
# gemini-3.5-flash allows only 20 per day, so it is not used (it ran out by mid-morning).
GEMINI_MODELS = [m.strip() for m in os.getenv(
    "GEMINI_MODELS", "gemini-3.5-flash-lite,gemini-3.1-flash-lite,gemini-flash-lite-latest").split(",") if m.strip()]
_model_pause = {}   # model -> time until which it is skipped (after a 429 "daily limit used up")
REFRESH_SEC = int(os.getenv("NEWS_REFRESH_SEC", "300"))   # ~80 Gemini calls per trading day, well inside the free limit

POS = ["rally", "surge", "jump", "gain", "record high", "rate cut", "inflow", "buying", "upgrade", "beats",
       "strong", "rebound", "bullish", "soars", "climbs", "optimism", "deal", "stimulus", "ceasefire", "cools"]
NEG = ["crash", "plunge", "fall", "slump", "selloff", "sell-off", "rate hike", "outflow", "selling", "downgrade",
       "misses", "weak", "bearish", "tumbles", "slides", "fear", "war", "attack", "recession", "tariff", "sanction",
       "default", "inflation rises", "hawkish", "turmoil"]
RISK = ["rbi policy", "monetary policy", "budget", "fed decision", "fomc", "election result", "war", "attack",
        "circuit breaker", "lower circuit", "emergency", "crash"]


class NewsBrain:
    def __init__(self):
        self.state = {"score": 0.0, "bias": "NEUTRAL", "risk": "LOW", "block_new_trades": False,
                      "summary": "Waiting for first news scan...", "events": [], "headlines": [],
                      "source": "none", "updated": None, "error": None}
        self.lock = threading.Lock()
        self.last = 0.0
        self.perf_context = ""          # set by the trader: recent trade results
        try:
            self.memory = json.loads(MEMORY_FILE.read_text(encoding="utf-8"))
        except Exception:
            self.memory = []

    # ── headlines ──
    def fetch_headlines(self, max_age_h=18, limit=40):
        seen, out = set(), []
        now = datetime.now(timezone.utc)
        for url in FEEDS:
            try:
                r = requests.get(url, headers={"User-Agent": UA}, timeout=12)
                root = ET.fromstring(r.content)
                for it in root.iter("item"):
                    title = (it.findtext("title") or "").strip()
                    if not title:
                        continue
                    key = re.sub(r"\W+", "", title.lower())[:80]
                    if key in seen:
                        continue
                    pub = it.findtext("pubDate")
                    try:
                        ts = parsedate_to_datetime(pub)
                        if ts.tzinfo is None:
                            ts = ts.replace(tzinfo=timezone.utc)
                    except Exception:
                        ts = now
                    age_h = (now - ts).total_seconds() / 3600
                    if age_h > max_age_h:
                        continue
                    seen.add(key)
                    out.append({"title": title, "time": ts.astimezone(IST).strftime("%d-%b %H:%M"),
                                "age_h": round(age_h, 1), "link": it.findtext("link") or ""})
            except Exception:
                continue
        out.sort(key=lambda x: x["age_h"])
        return out[:limit]

    # ── scorers ──
    @staticmethod
    def keyword_score(headlines):
        total, events, risk_hits = 0.0, [], []
        for h in headlines:
            t = h["title"].lower()
            w = 1.0 if h["age_h"] < 3 else 0.6 if h["age_h"] < 8 else 0.3  # recent news matters more
            p = sum(k in t for k in POS)
            n = sum(k in t for k in NEG)
            total += w * (p - n)
            if any(k in t for k in RISK) and h["age_h"] < 6:
                risk_hits.append(h["title"])
            if p or n:
                events.append(h["title"])
        score = max(-1.0, min(1.0, total / max(6, len(headlines) / 2)))
        risk = "HIGH" if len(risk_hits) >= 2 else "MEDIUM" if risk_hits else "LOW"
        return {"score": round(score, 2), "risk": risk, "block_new_trades": False,
                "summary": f"Keyword scan of {len(headlines)} headlines. "
                           + (f"Risk words found: {risk_hits[0][:90]}" if risk_hits else "No major risk events found."),
                "events": events[:6], "source": "keywords"}

    def gemini_score(self, headlines, market_ctx):
        key = os.getenv("GEMINI_API_KEY", "")
        if not key:
            return None
        past = "\n".join(f"- {m['time']}: score {m['score']:+.2f}, risk {m['risk']} - {m['summary'][:140]}"
                         for m in self.memory[-8:]) or "- none yet"
        lines = "\n".join(f"- [{h['time']}] {h['title']}" for h in headlines[:35])
        prompt = f"""You are a risk analyst for an intraday Indian index options trader (NIFTY / BANKNIFTY).
Current time (IST): {datetime.now(IST).strftime('%d-%b-%Y %H:%M')}
Technical context: {market_ctx}

Your previous calls (memory, oldest first):
{past}

How the bot has been doing recently (learn from this - if your past calls were wrong, adjust):
{self.perf_context or "- no trades yet"}

Recent headlines:
{lines}

Judge only what is likely to move Indian indices TODAY. Reply with JSON only:
{{"score": <number -1 (very bearish) to 1 (very bullish)>,
  "risk": "LOW" | "MEDIUM" | "HIGH",
  "block_new_trades": <true ONLY for a scheduled event in the next ~60 minutes (RBI/Fed decision, budget speech, election result) or sudden breaking news (war, terror attack). A normal falling or rising market is NOT a reason - put the direction in "score" instead>,
  "summary": "<2 short sentences in simple English>",
  "events": ["<key event 1>", "<key event 2>", "<key event 3>"]}}"""
        last_err = None
        for model in GEMINI_MODELS:
            if time.time() < _model_pause.get(model, 0):
                continue
            try:
                r = requests.post(f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent",
                                  params={"key": key}, timeout=30, json={
                                      "contents": [{"parts": [{"text": prompt}]}],
                                      "generationConfig": {"temperature": 0.2, "responseMimeType": "application/json"},
                                  })
                r.raise_for_status()
                text = r.json()["candidates"][0]["content"]["parts"][0]["text"]
                break
            except Exception as e:
                last_err = f"{model}: {str(e)[:100]}"
                if "429" in str(e):
                    _model_pause[model] = time.time() + 3600   # limit used up - skip this model for an hour
        else:
            raise RuntimeError(last_err)
        d = json.loads(text[text.find("{"): text.rfind("}") + 1])
        return {"score": round(max(-1.0, min(1.0, float(d.get("score", 0)))), 2),
                "risk": str(d.get("risk", "LOW")).upper(),
                "block_new_trades": bool(d.get("block_new_trades", False)),
                "summary": str(d.get("summary", ""))[:400],
                "events": [str(e)[:160] for e in (d.get("events") or [])][:5],
                "source": f"gemini ({model})"}

    # ── public ──
    def refresh(self, market_ctx="", force=False):
        if not force and time.time() - self.last < REFRESH_SEC:
            return self.get()
        self.last = time.time()
        err = None
        heads = self.fetch_headlines()
        res = None
        try:
            res = self.gemini_score(heads, market_ctx) if heads else None
        except Exception as e:
            err = f"Gemini failed, using keyword scan: {str(e)[:120]}"
        if res is None:
            res = self.keyword_score(heads)
        res["bias"] = "BULLISH" if res["score"] >= 0.25 else "BEARISH" if res["score"] <= -0.25 else "NEUTRAL"
        res["headlines"] = heads[:15]
        res["updated"] = datetime.now(IST).strftime("%d-%b %H:%M:%S")
        res["error"] = err
        res["gemini_enabled"] = bool(os.getenv("GEMINI_API_KEY"))
        with self.lock:
            self.state = res
        if res["source"].startswith("gemini"):
            self.memory = (self.memory + [{"time": res["updated"], "score": res["score"], "risk": res["risk"],
                                           "summary": res["summary"]}])[-200:]
            try:
                MEMORY_FILE.write_text(json.dumps(self.memory, indent=1), encoding="utf-8")
            except Exception:
                pass
        return res

    def get(self):
        with self.lock:
            return dict(self.state)


brain = NewsBrain()

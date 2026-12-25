"""
Strategy parameters.

The values that make this bot work (how deep in-the-money it buys, the exit distances, the alignment
thresholds, the condor strikes) are supplied at runtime from the STRATEGY_CONFIG environment variable
(a JSON string, kept as an encrypted secret). The defaults below are only neutral placeholders so the
program runs without that secret; they are not the tuned settings.

Secret shape:
  {"cfg": {...}, "setups": {...}, "condor": {...}}
"""
import json
import os
from pathlib import Path

try:  # so a local .env (git-ignored) also supplies STRATEGY_CONFIG, not just real env vars
    from dotenv import load_dotenv
    _root = Path(__file__).resolve().parent
    load_dotenv(_root.parent / ".env")
    load_dotenv(_root / ".env")
except Exception:
    pass

_S = {}
try:
    _S = json.loads(os.getenv("STRATEGY_CONFIG", "") or "{}")
    if not isinstance(_S, dict):
        _S = {}
except Exception:
    _S = {}


def cfg(key, default):
    return _S.get("cfg", {}).get(key, default)


def setup(key, default):
    return _S.get("setups", {}).get(key, default)


def condor(key, default):
    return _S.get("condor", {}).get(key, default)


def loaded():
    return bool(_S)

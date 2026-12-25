#!/usr/bin/env bash
# One-time setup on a fresh Ubuntu server (Oracle Cloud Always Free, or any VPS).
# Usage (on the server, inside the copied project folder):
#     bash deploy/setup_server.sh
set -euo pipefail

APP_DIR="$(cd "$(dirname "$0")/.." && pwd)"
USER_NAME="$(whoami)"
echo "Installing into $APP_DIR as $USER_NAME"

sudo apt-get update -y
sudo apt-get install -y python3 python3-venv python3-pip tzdata
sudo timedatectl set-timezone Asia/Kolkata || true

python3 -m venv "$APP_DIR/venv"
"$APP_DIR/venv/bin/pip" install --upgrade pip
"$APP_DIR/venv/bin/pip" install -r "$APP_DIR/dashboard/requirements.txt"

if [ ! -f "$APP_DIR/.env" ]; then
  echo "WARNING: $APP_DIR/.env not found - copy your .env file here (BOT_TOKEN, CHAT_ID, GEMINI_API_KEY)."
fi
grep -q '^HOST=' "$APP_DIR/.env" 2>/dev/null || echo "HOST=0.0.0.0" >> "$APP_DIR/.env"
if ! grep -q '^DASHBOARD_PASSWORD=' "$APP_DIR/.env" 2>/dev/null; then
  PW="$(tr -dc 'A-Za-z0-9' </dev/urandom | head -c 12)"
  echo "DASHBOARD_PASSWORD=$PW" >> "$APP_DIR/.env"
  echo "Dashboard password created and saved in .env (any username works)."
fi

# systemd service: starts on boot, restarts on crash, runs 24/7
sudo tee /etc/systemd/system/signal-board.service >/dev/null <<EOF
[Unit]
Description=Options Signal Board + paper trading bot
After=network-online.target
Wants=network-online.target

[Service]
User=$USER_NAME
WorkingDirectory=$APP_DIR
ExecStart=$APP_DIR/venv/bin/python $APP_DIR/dashboard/app.py
Restart=always
RestartSec=10
Environment=PYTHONUNBUFFERED=1

[Install]
WantedBy=multi-user.target
EOF

sudo systemctl daemon-reload
sudo systemctl enable --now signal-board

# open port 8050 in the server firewall (Oracle Ubuntu images block it by default)
sudo iptables -I INPUT 6 -m state --state NEW -p tcp --dport 8050 -j ACCEPT || true
sudo sh -c 'command -v netfilter-persistent >/dev/null && netfilter-persistent save' || true

sleep 5
systemctl --no-pager status signal-board | head -15
echo
echo "Done. Dashboard: http://<server-public-ip>:8050"
echo "Live logs:  journalctl -u signal-board -f"
echo "Quick check that NSE works from this server:"
"$APP_DIR/venv/bin/python" - <<'PY'
import sys; sys.path.insert(0, "dashboard")
import engine
try:
    ch = engine.option_chain(engine.resolve("NIFTY"))
    print("NSE option chain OK - NIFTY spot", ch["records"]["underlyingValue"])
except Exception as e:
    print("NSE option chain FAILED from this server:", e)
PY

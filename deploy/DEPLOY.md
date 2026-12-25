# Run the bot 24/7 for free

There are two options:
- **A. Render (free, no card).** The same setup as your COSEC bot. This is the one we're using.
- **B. Oracle Cloud Always Free.** Free forever, with a permanent disk and an Indian server. It's the fallback if NSE blocks Render.

---

# A. Render

**How the bot handles Render's free-tier limits:**
- **Sleep after 15 min with no traffic.** The bot pings its own `/health` page every 4 minutes. A free external pinger is the backup (step 5).
- **Files wiped on every restart.** All records (trades, ML memory, Gemini memory) are backed up as one **pinned file in your Telegram chat**. That file is updated every 30 minutes, after every trade, at the end of day, and right before Render shuts the app down. After a restart the bot restores everything from it automatically. **Never unpin or delete that message.**
- **No India region.** The server is in Singapore. If NSE blocks it, option prices fall back to estimates (see the end of this guide).

### 1. Put the code on GitHub
The code goes into a **private** repo, e.g. `options-signal-board`. `.env` is git-ignored, so your keys are not uploaded.

### 2. Create the service
1. Go to https://dashboard.render.com and choose **New → Blueprint**.
2. Pick the repo. Render reads `render.yaml` and creates a free web service called `options-signal-board` in Singapore.
3. It asks for the secret values. Copy them from your `.env` file:

| Key | Value |
|---|---|
| `BOT_TOKEN` | same as in `.env` |
| `CHAT_IDS` | your two chat IDs, comma-separated (the two `CHAT_ID=` lines in `.env`) |
| `GEMINI_API_KEY` | same as in `.env` |
| `DASHBOARD_PASSWORD` | any password you choose; the dashboard is public on Render |

4. Click **Apply**. The first build takes ~3 minutes.

### 3. Check it works
1. Within a minute of starting, Telegram should show **"Paper trading bot started"**.
2. Soon after, a **pinned backup file** appears in the chat.
3. Open `https://options-signal-board.onrender.com` (the exact URL is shown on Render). Log in with any username plus your `DASHBOARD_PASSWORD`.
4. Check the **Signals** tab:
   - If the spot source says **"NSE live"**, NSE works from Render.
   - If it says **"Yahoo"**, NSE is blocked (see the end of this guide).

### 4. Logs
Render dashboard → your service → **Logs**.

### 5. Backup pinger (recommended)
Render can still sleep if the app restarts and nothing calls it. A free external pinger fixes that:
1. Sign up at https://cron-job.org (free).
2. Create a cron job:
   - URL: `https://<your-app>.onrender.com/health`
   - Every **5 minutes**
3. (UptimeRobot works the same way.)

### Updating the code later
Push to GitHub and Render redeploys automatically. Records survive because the bot backs up before shutdown and restores on start.

---

# B. Oracle Cloud (alternative)

**Why this one:**
- It's free forever (not a trial), it never sleeps, and its disk is permanent, so records stay on the server.
- A Mumbai server has an Indian IP, so NSE is less likely to block it.

You need to do steps 1–3 yourself. Sign-up needs your own card for identity verification; Oracle does not charge on Always Free.

## 1. Create the account
1. Go to https://www.oracle.com/cloud/free/ and click **Start for free**.
2. Choose home region **India West (Mumbai)**. This can't be changed later.

## 2. Create the server
1. Go to **Menu → Compute → Instances → Create instance**.
2. Image: **Canonical Ubuntu 24.04**.
3. Shape: **VM.Standard.E2.1.Micro** (Always Free).
   - Or **Ampere A1 Flex** with 1 OCPU / 6 GB, also free, if it's available.
4. Under **Add SSH keys**, choose **Generate a key pair** and **download the private key**. Save it as `C:\Users\<you>\oracle.key`.
5. Click **Create**. Copy the **Public IP address** when it shows.

## 3. Open the dashboard port
1. On the instance page, click the **Subnet**, then the **Default Security List**.
2. Click **Add Ingress Rules**:
   - Source CIDR `0.0.0.0/0`
   - IP protocol TCP
   - Destination port `8050`

## 4. Copy the bot to the server (from PowerShell on your PC)
Replace `IP` with your server's public IP:
```powershell
ssh -i $HOME\oracle.key ubuntu@IP "mkdir -p ~/signal-board"
```
```powershell
scp -i $HOME\oracle.key -r E:\Bots\Trading-bot-2\dashboard E:\Bots\Trading-bot-2\deploy E:\Bots\Trading-bot-2\.env ubuntu@IP:~/signal-board/
```

## 5. Install and start (one command)
```powershell
ssh -i $HOME\oracle.key ubuntu@IP "cd ~/signal-board && sed -i 's/\r$//' deploy/setup_server.sh && bash deploy/setup_server.sh"
```
At the end it prints whether NSE works from the server.
- You should also get a Telegram message saying "Paper trading bot started".
- Dashboard: `http://IP:8050`. Log in with any username plus the password the script saved. To see the password:
```powershell
ssh -i $HOME\oracle.key ubuntu@IP "grep DASHBOARD_PASSWORD ~/signal-board/.env"
```

## Everyday commands
| What | Command (run through `ssh -i $HOME\oracle.key ubuntu@IP "..."`) |
|---|---|
| Live log | `journalctl -u signal-board -f` |
| Restart | `sudo systemctl restart signal-board` |
| Stop | `sudo systemctl stop signal-board` |
| Status | `systemctl status signal-board` |

**Update the code after changes:** re-run the `scp` command from step 4, then restart.

**Back up the records:**
```powershell
scp -i $HOME\oracle.key -r ubuntu@IP:~/signal-board/dashboard/data E:\Bots\Trading-bot-2\backup
```
You can also download the CSVs from the dashboard's Paper Trading tab.

## If NSE is blocked from the server
The setup script tells you. If it fails:
- Option prices fall back to the theoretical (Black-Scholes) price, and spot falls back to Yahoo.
- The bot keeps working, but fills are less exact.

The proper fix is a free broker data API (e.g. Angel One SmartAPI or Upstox). That gives true tick-by-tick live prices from any server. Ask and it can be plugged into `trader.py`'s `LiveFeed`.

## Until the server is ready
Run it on your PC by double-clicking `deploy\run_on_windows.bat`. The PC must stay on and must not sleep during market hours. It restarts itself if it crashes.

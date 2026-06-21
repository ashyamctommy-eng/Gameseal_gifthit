# GameSeal Telegram Bot — Railway Deployment Guide

Step-by-step to deploy this bot on Railway.

---

## Prerequisites

- A **GitHub** account
- A **Railway** account (railway.app — free tier available)
- A **Telegram bot token** from [@BotFather](https://t.me/BotFather)
- Your **Telegram user ID** (message [@userinfobot](https://t.me/userinfobot))

---

## Step 1: Prepare Files

Make sure these files exist in your project:

| File | Purpose |
|---|---|
| `gameseal_bot.py` | Main bot |
| `requirements.txt` | Dependencies (python-telegram-bot, requests) |
| `Procfile` | Tells Railway how to start the worker |
| `railway.toml` | Volume mount for persistent data |
| `.env.example` | Template for environment variables |
| `.gitignore` | Ignores data/, __pycache__/, .env |

---

## Step 2: Push to GitHub

```bash
# Initialize and push
cd gameseal-bot/
git init
git add .
git commit -m "Initial commit: GameSeal Telegram Bot v5"
git branch -M main
git remote add origin https://github.com/YOUR_USERNAME/gameseal-bot.git
git push -u origin main
```

---

## Step 3: Deploy to Railway

### Option A: Railway Dashboard (Easiest)

1. Go to [railway.app](https://railway.app) and log in
2. Click **New Project** → **Deploy from GitHub repo**
3. Select your `gameseal-bot` repo
4. Railway auto-detects Python from `requirements.txt` — no build config needed

### Option B: Railway CLI

```bash
# Install Railway CLI
npm i -g @railway/cli

# Login
railway login

# In your project directory
railway init
railway up
```

---

## Step 4: Set Environment Variables

In the Railway dashboard, go to your project → **Variables** → add:

| Variable | Value | Required |
|---|---|---|
| `BOT_TOKEN` | `123456:ABCdef...` from @BotFather | ✅ Yes |
| `ADMIN_IDS` | `123456789` (your Telegram user ID) | ✅ Yes |
| `CONTACT` | `@Poriot_ke` | Optional |
| `MAX_CONCURRENT_USERS` | `3` | Optional |
| `WAVE_SIZE` | `3` | Optional |
| `RETRY_MAX` | `2` | Optional |

All other settings use sensible defaults (see `.env.example`).

**Do NOT hardcode these in the script** — they're already reading from environment variables.

---

## Step 5: Add a Volume for Persistent Data

In the Railway dashboard:

1. Go to your project → **Variables** tab
2. Scroll to **Volumes** section
3. Click **Add Volume**
   - **Mount Path:** `/app/data`
   - **Name:** `data` (or any name)

This persists `data/access.json`, `data/keys.json`, `data/proxies.json`, and `data/results/` across restarts and deploys.

Alternatively, `railway.toml` already defines the volume — Railway should auto-detect it.

---

## Step 6: Start the Bot

Railway will automatically start the process (defined in `Procfile` as `worker: python gameseal_bot.py`).

Check the **Deployments** tab → **Logs** to verify it started:

```
2026-06-20 19:00:00 - gameseal_bot - INFO - Bot v5 starting — proxies: 0 alive: 0
Dashboard → http://0.0.0.0:8080
```

---

## Step 7: Verify on Telegram

Open Telegram, find your bot, and send:

```
/start
```

If the bot replies, it's live. Add proxies:

```
/addproxy
→ [paste your proxies, one per line]
```

---

## Updating the Bot

```bash
# Make changes locally
git add .
git commit -m "Updated X feature"
git push

# Railway auto-deploys from main branch
# Data in /app/data volume survives the redeploy
```

---

## Troubleshooting

| Problem | Fix |
|---|---|
| Bot doesn't reply | Check **Logs** — did it crash on startup? Verify `BOT_TOKEN` is set |
| "No module named 'requests'" | Railway installs from `requirements.txt` — check it exists |
| Data lost after deploy | Volume not mounted. Go to **Variables → Volumes** and add `/app/data` |
| "SyntaxError" in logs | You modified `gameseal_bot.py` and broke something. Check the exact error line |
| Dashboard unreachable | Railway assigns a domain. Find it under **Settings → Networking → Public Networking** |
| Bot replies "Admin only" | Your Telegram ID isn't in `ADMIN_IDS`. Check the env var |

---

## Permanent URLs

Railway assigns a `*.railway.app` domain to each service.  
To access the web dashboard, enable **Public Networking** in your service settings.

---

## File Structure on Railway

```
/app/
├── gameseal_bot.py       # Bot (your code)
├── requirements.txt       # Dependencies
├── Procfile               # Start command
├── railway.toml           # Project config
├── data/                  # PERSISTED VOLUME
│   ├── access.json        # User access records
│   ├── keys.json          # Redeem keys
│   ├── proxies.json       # Proxy list
│   └── results/           # Batch result files
│       └── ...
```

Everything in `/app/data/` survives restarts. Everything else is fresh on each deploy.

# GameSeal Telegram Bot v5

Telegram bot for GameSeal card checking with proxy rotation, access control, wave batching, auto-retry, per-proxy stats, and a live web dashboard.

---

## Core Rules

- **Proxy required** — no proxy = no card checking
- **Access required** — `/redeem` a key or be an admin
- **Data persists** — access, keys, proxies, results all saved to `data/`

---

## Quick Start

```bash
pip install -r requirements.txt
python gameseal_bot.py
```

Set environment variables or edit the config section at the top of `gameseal_bot.py`.

---

## Commands

### User

| Command | Description |
|---|---|
| `/sc <card>` | Single card check (replaces `/chk`) |
| `/addcard` | Load cards (paste or `.txt` file) |
| `/msc` | Mass check — reply to card confirmation for instant start |
| `/addproxy` | Add proxies (paste, upload, or reply to message) |
| `/redeem <key>` | Activate an access key |
| `/setid <id>` | Set your PUBG ID (default: `51458699098`) |
| `/myid` | Show your current PUBG ID |
| `/mystats` | Your stats + proxy count + remaining access |
| `/cancel` | Cancel operation |

### Admin

| Command | Description |
|---|---|
| `/proxycheck` | Test all proxies, auto-remove dead ones |
| `/proxycount` | Per-proxy usage stats + top proxies table |
| `/delproxy` | Clear all proxies |
| `/genkey <days> [n]` | Generate 1 or N redeem keys |
| `/keys` | List all keys + used/unused |
| `/adduser <id> <days>` | Grant access directly |
| `/setrate <N>` | Change rate limit (0 = disabled) |
| `/results` | All users' stats |
| `/export` | Download all results as CSV |

---

## Proxy System

### Supported formats

```
http://user:pass@1.2.3.4:8080      ← standard
socks5://1.2.3.4:1080              ← SOCKS5
1.2.3.4:3128                       ← defaults to http
1.2.3.4:8080:user:pass             ← common list format
user:pass@1.2.3.4:8080             ← no scheme
socks4://6.7.8.9:4145              ← SOCKS4
```

### Tags

Append tags after the URL for BIN-based routing:

```
http://1.2.3.4:8080 US,RESIDENTIAL
socks5://5.6.7.8:1080 RU,MOBILE
```

### BIN-Based Routing

Cards automatically route through proxies with matching region tags:

| Card starts with | Preferred tag |
|---|---|
| `4` (Visa) | US |
| `5` (MasterCard) | US |
| `3` (Amex/JCB) | US, EU |
| `6` (Discover) | US |

### Auto-Ejection

A proxy is removed from rotation after **3 consecutive failures** (timeout, connection error, 5xx). A single success resets the streak.

---

## Web Dashboard

When the bot is running, visit `http://localhost:8080` for a live dashboard:

```
http://0.0.0.0:8080          — HTML dashboard
http://0.0.0.0:8080/api/stats — JSON API
```

Shows: proxy count, alive/dead, per-proxy stats, active sessions, user stats.

---

## Environment Variables

All config can be set via environment variables:

| Variable | Required | Default |
|---|---|---|
| `BOT_TOKEN` | ✅ Yes | — |
| `ADMIN_IDS` | ✅ Yes | — |
| `CONTACT` | No | `@Poriot_ke` |
| `WAVE_SIZE` | No | `3` |
| `WAVE_DELAY` | No | `2.0` |
| `MAX_WORKERS` | No | `5` |
| `RETRY_MAX` | No | `2` |
| `RETRY_DELAY` | No | `1.5` |
| `MAX_CONCURRENT_USERS` | No | `3` |
| `PROXY_MAX_FAIL` | No | `3` |
| `DASHBOARD_PORT` | No | `8080` (or `$PORT`) |

---

## Railway Deployment

See `DEPLOY_RAILWAY.md` for full step-by-step.

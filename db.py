"""
SQLite-backed persistence for NEXMOVE.

Replaces the old users.json / user_data.json flat-file storage.

WHY THIS FIXES "data disappears the next day":
  - The old code loaded the whole JSON file into memory once per browser
    session and only ever wrote it back as a single full overwrite. If the
    app process restarted (idle sleep, redeploy, etc.) on a host with a
    non-persistent filesystem, or if two users' sessions raced to overwrite
    the same file, whichever write happened last silently won -- and
    everything the other session had just saved was gone.
  - Here, every read/write is scoped to a single row (one user, one email
    account, one log line) via real SQL, and every mutation is written
    immediately. Two concurrent users writing different rows can no longer
    stomp on each other's data. (This does NOT fix the separate "the whole
    login session is a single shared file" bug -- that's issue #3, still to
    do -- but it fixes the storage layer this depends on.)

NOTE: If this app is deployed somewhere with an ephemeral/non-persistent
filesystem (container filesystem that resets on restart/redeploy), the
*.db file itself will still be wiped on restart. Moving to SQLite makes the
storage correct, but you also need the deployment to write this .db file to
a persistent volume/disk (or move to a hosted DB) for that scenario. Flag
this to your hosting provider if issue #1 still recurs after this fix.
"""
from __future__ import annotations

import hashlib
import json
import sqlite3
import threading
from pathlib import Path
from typing import Any, Dict, List, Optional

APP_DIR = Path(__file__).resolve().parent
DB_PATH = APP_DIR / "nexmove_data.db"

# Legacy JSON files -- only read once, during first-run migration.
LEGACY_USERS_FILE = APP_DIR / "users.json"
LEGACY_DATA_FILE = APP_DIR / "user_data.json"

ADMIN_ROLE = "admin"
EMPLOYEE_ROLE = "employee"

_local = threading.local()


def _conn() -> sqlite3.Connection:
    conn = getattr(_local, "conn", None)
    if conn is None:
        conn = sqlite3.connect(DB_PATH, timeout=30, check_same_thread=False)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL;")   # better concurrent read/write behaviour
        conn.execute("PRAGMA busy_timeout=30000;")
        _local.conn = conn
    return conn


def _now() -> str:
    from datetime import datetime
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def _password_hash(password: str) -> str:
    return hashlib.sha256(password.encode("utf-8")).hexdigest()


SCHEMA = """
CREATE TABLE IF NOT EXISTS users (
    username TEXT PRIMARY KEY,
    password_hash TEXT NOT NULL,
    role TEXT NOT NULL,
    active INTEGER NOT NULL DEFAULT 1,
    created_date TEXT,
    updated_at TEXT
);

CREATE TABLE IF NOT EXISTS email_accounts (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    owner_username TEXT NOT NULL,
    email TEXT NOT NULL,
    app_password TEXT NOT NULL,
    added_at TEXT,
    UNIQUE(owner_username, email)
);

CREATE TABLE IF NOT EXISTS email_counters (
    email TEXT PRIMARY KEY,
    sent_count INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS campaigns (
    campaign_id TEXT PRIMARY KEY,
    employee_username TEXT NOT NULL,
    sender TEXT,
    subject TEXT,
    valid_leads INTEGER,
    sent INTEGER,
    failed INTEGER,
    removed_invalid_or_duplicate INTEGER,
    status TEXT,
    created_at TEXT
);

CREATE TABLE IF NOT EXISTS send_logs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    employee_username TEXT NOT NULL,
    campaign_id TEXT,
    timestamp TEXT,
    sender TEXT,
    recipient TEXT,
    subject TEXT,
    status TEXT,
    error TEXT
);
CREATE INDEX IF NOT EXISTS idx_send_logs_user ON send_logs(employee_username);
CREATE INDEX IF NOT EXISTS idx_campaigns_user ON campaigns(employee_username);
CREATE INDEX IF NOT EXISTS idx_email_accounts_owner ON email_accounts(owner_username);

CREATE TABLE IF NOT EXISTS sessions (
    token TEXT PRIMARY KEY,
    username TEXT NOT NULL,
    created_at TEXT,
    expires_at TEXT
);
"""


def init_db() -> None:
    conn = _conn()
    conn.executescript(SCHEMA)
    conn.commit()
    _migrate_from_legacy_json_if_empty()
    _seed_default_users_if_empty()


def _seed_default_users_if_empty() -> None:
    conn = _conn()
    row = conn.execute("SELECT COUNT(*) AS c FROM users").fetchone()
    if row["c"] > 0:
        return
    defaults = [
        ("admin123", "pass786", ADMIN_ROLE),
        ("Emily", "secure123", EMPLOYEE_ROLE),
        ("member2", "welcome2026", EMPLOYEE_ROLE),
    ]
    for username, password, role in defaults:
        upsert_user({
            "username": username, "password_hash": _password_hash(password),
            "role": role, "active": True, "created_date": _now(), "updated_at": _now(),
        })


def _migrate_from_legacy_json_if_empty() -> None:
    """One-time import of the old users.json / user_data.json into SQLite,
    so switching storage backends doesn't wipe out data that's already
    sitting in those files right now."""
    conn = _conn()
    already_has_users = conn.execute("SELECT COUNT(*) AS c FROM users").fetchone()["c"] > 0
    if already_has_users:
        return  # DB already populated (either seeded or migrated before) -- don't re-import.

    if LEGACY_USERS_FILE.exists():
        try:
            raw_users = json.loads(LEGACY_USERS_FILE.read_text(encoding="utf-8"))
            for username, record in (raw_users or {}).items():
                if not isinstance(record, dict):
                    continue
                upsert_user({
                    "username": str(record.get("username") or username).strip(),
                    "password_hash": record.get("password_hash") or _password_hash(str(record.get("password", ""))),
                    "role": (record.get("role") or EMPLOYEE_ROLE).lower(),
                    "active": bool(record.get("active", True)),
                    "created_date": record.get("created_date") or _now(),
                    "updated_at": record.get("updated_at") or _now(),
                })
        except Exception:
            pass  # if the legacy file is corrupt, fall through to default seeding

    if LEGACY_DATA_FILE.exists():
        try:
            raw_data = json.loads(LEGACY_DATA_FILE.read_text(encoding="utf-8"))
            for username, accounts in (raw_data.get("user_emails_db") or {}).items():
                sync_email_accounts(username, accounts or [])
            for email, count in (raw_data.get("email_counters") or {}).items():
                set_email_counter(email, int(count or 0))
            for username, campaigns in (raw_data.get("campaigns") or {}).items():
                for c in campaigns or []:
                    if c.get("campaign_id"):
                        add_campaign(username, c)
            for username, logs in (raw_data.get("send_logs") or {}).items():
                for log in logs or []:
                    add_send_log(username, log)
        except Exception:
            pass


# ------------------------- USERS -------------------------

def get_all_users() -> Dict[str, Dict[str, Any]]:
    rows = _conn().execute("SELECT * FROM users").fetchall()
    return {r["username"]: dict(r) | {"active": bool(r["active"])} for r in rows}


def upsert_user(user: Dict[str, Any]) -> None:
    conn = _conn()
    conn.execute("""
        INSERT INTO users (username, password_hash, role, active, created_date, updated_at)
        VALUES (:username, :password_hash, :role, :active, :created_date, :updated_at)
        ON CONFLICT(username) DO UPDATE SET
            password_hash=excluded.password_hash, role=excluded.role, active=excluded.active,
            updated_at=excluded.updated_at
    """, {**user, "active": int(bool(user.get("active", True)))})
    conn.commit()


def delete_user(username: str) -> None:
    conn = _conn()
    conn.execute("DELETE FROM users WHERE username=?", (username,))
    conn.commit()  # activity/send logs intentionally kept for reporting history


def rename_user(old_username: str, new_username: str) -> None:
    """Cascades a username change across every table that references it."""
    conn = _conn()
    conn.execute("UPDATE users SET username=? WHERE username=?", (new_username, old_username))
    conn.execute("UPDATE email_accounts SET owner_username=? WHERE owner_username=?", (new_username, old_username))
    conn.execute("UPDATE campaigns SET employee_username=? WHERE employee_username=?", (new_username, old_username))
    conn.execute("UPDATE send_logs SET employee_username=? WHERE employee_username=?", (new_username, old_username))
    conn.commit()


# ------------------------- EMAIL ACCOUNTS -------------------------

def get_all_email_accounts() -> Dict[str, List[Dict[str, Any]]]:
    rows = _conn().execute("SELECT owner_username, email, app_password, added_at FROM email_accounts ORDER BY id").fetchall()
    grouped: Dict[str, List[Dict[str, Any]]] = {}
    for r in rows:
        grouped.setdefault(r["owner_username"], []).append(
            {"email": r["email"], "app_password": r["app_password"], "added_at": r["added_at"], "owner": r["owner_username"]}
        )
    return grouped


def sync_email_accounts(username: str, accounts: List[Dict[str, Any]]) -> None:
    """Replaces exactly this user's email accounts to match `accounts`. Scoped
    to `username` only -- never touches any other user's rows."""
    conn = _conn()
    conn.execute("DELETE FROM email_accounts WHERE owner_username=?", (username,))
    for acc in accounts:
        conn.execute(
            "INSERT OR IGNORE INTO email_accounts (owner_username, email, app_password, added_at) VALUES (?,?,?,?)",
            (username, acc.get("email", ""), acc.get("app_password", ""), acc.get("added_at", _now())),
        )
    conn.commit()


# ------------------------- EMAIL COUNTERS -------------------------

def get_email_counters() -> Dict[str, int]:
    rows = _conn().execute("SELECT email, sent_count FROM email_counters").fetchall()
    return {r["email"]: r["sent_count"] for r in rows}


def set_email_counter(email: str, value: int) -> None:
    conn = _conn()
    conn.execute(
        "INSERT INTO email_counters (email, sent_count) VALUES (?,?) "
        "ON CONFLICT(email) DO UPDATE SET sent_count=excluded.sent_count",
        (email, int(value)),
    )
    conn.commit()


def increment_email_counter(email: str, by: int = 1) -> None:
    conn = _conn()
    conn.execute(
        "INSERT INTO email_counters (email, sent_count) VALUES (?,?) "
        "ON CONFLICT(email) DO UPDATE SET sent_count = sent_count + ?",
        (email, int(by), int(by)),
    )
    conn.commit()


def delete_email_counter(email: str) -> None:
    conn = _conn()
    conn.execute("DELETE FROM email_counters WHERE email=?", (email,))
    conn.commit()


# ------------------------- CAMPAIGNS -------------------------

def get_campaigns_grouped() -> Dict[str, List[Dict[str, Any]]]:
    rows = _conn().execute("SELECT * FROM campaigns ORDER BY created_at").fetchall()
    grouped: Dict[str, List[Dict[str, Any]]] = {}
    for r in rows:
        d = dict(r)
        grouped.setdefault(d["employee_username"], []).append(d)
    return grouped


def add_campaign(username: str, campaign: Dict[str, Any]) -> None:
    conn = _conn()
    conn.execute("""
        INSERT OR REPLACE INTO campaigns
        (campaign_id, employee_username, sender, subject, valid_leads, sent, failed, removed_invalid_or_duplicate, status, created_at)
        VALUES (:campaign_id, :employee_username, :sender, :subject, :valid_leads, :sent, :failed, :removed_invalid_or_duplicate, :status, :created_at)
    """, {
        "campaign_id": campaign.get("campaign_id"),
        "employee_username": username,
        "sender": campaign.get("sender"),
        "subject": campaign.get("subject"),
        "valid_leads": campaign.get("valid_leads", 0),
        "sent": campaign.get("sent", 0),
        "failed": campaign.get("failed", 0),
        "removed_invalid_or_duplicate": campaign.get("removed_invalid_or_duplicate", 0),
        "status": campaign.get("status"),
        "created_at": campaign.get("created_at", _now()),
    })
    conn.commit()


def update_campaign_status(campaign_id: str, status: str, sent: int, failed: int) -> None:
    """Called at the end of a send run (success, partial, or crash-recovery
    path) so a campaign row never sits at a stale 'In Progress' forever."""
    conn = _conn()
    conn.execute(
        "UPDATE campaigns SET status=?, sent=?, failed=? WHERE campaign_id=?",
        (status, sent, failed, campaign_id),
    )
    conn.commit()


# ------------------------- SEND LOGS / ACTIVITY -------------------------

def get_send_logs_grouped() -> Dict[str, List[Dict[str, Any]]]:
    rows = _conn().execute("SELECT * FROM send_logs ORDER BY id").fetchall()
    grouped: Dict[str, List[Dict[str, Any]]] = {}
    for r in rows:
        d = dict(r)
        grouped.setdefault(d["employee_username"], []).append(d)
    return grouped


def add_send_log(username: str, log: Dict[str, Any]) -> None:
    """Writes one send-log row immediately (not batched) -- so if a long
    sending run gets interrupted, everything sent so far is already saved."""
    conn = _conn()
    conn.execute("""
        INSERT INTO send_logs (employee_username, campaign_id, timestamp, sender, recipient, subject, status, error)
        VALUES (?,?,?,?,?,?,?,?)
    """, (
        username, log.get("campaign_id", ""), log.get("timestamp", _now()),
        log.get("sender", ""), log.get("recipient", ""), log.get("subject", ""),
        log.get("status", ""), log.get("error", ""),
    ))
    conn.commit()


def get_activity_logs() -> List[Dict[str, Any]]:
    """Activity logs are just send_logs viewed with the field names the UI
    expects -- no more keeping two copies of the same data in sync."""
    rows = _conn().execute("SELECT * FROM send_logs ORDER BY id").fetchall()
    return [{
        "employee_username": r["employee_username"],
        "campaign_id": r["campaign_id"],
        "sender_email": r["sender"],
        "recipient_email": r["recipient"],
        "subject": r["subject"],
        "status": r["status"],
        "timestamp": r["timestamp"],
        "error": r["error"],
    } for r in rows]


# ------------------------- SESSIONS (login persistence) -------------------------
# WHY THIS TABLE EXISTS:
# The old app stored "who is currently logged in" in a single shared
# session.json file with ONE username field. Every browser/device that
# checked "Remember me" overwrote that same file -- so a second person
# logging in silently logged the first person out (and vice versa), and
# any save made by the "wrong" now-orphaned session could stomp on real
# data. A session token table gives every browser/tab its own row, so
# logins are fully independent of each other.

SESSION_TTL_DAYS = 14


def create_session(username: str) -> str:
    import secrets
    from datetime import datetime, timedelta
    token = secrets.token_urlsafe(32)
    conn = _conn()
    conn.execute(
        "INSERT INTO sessions (token, username, created_at, expires_at) VALUES (?,?,?,?)",
        (token, username, _now(), (datetime.now() + timedelta(days=SESSION_TTL_DAYS)).strftime("%Y-%m-%d %H:%M:%S")),
    )
    conn.commit()
    return token


def get_session_username(token: str) -> Optional[str]:
    if not token:
        return None
    from datetime import datetime
    row = _conn().execute("SELECT username, expires_at FROM sessions WHERE token=?", (token,)).fetchone()
    if not row:
        return None
    try:
        if datetime.strptime(row["expires_at"], "%Y-%m-%d %H:%M:%S") < datetime.now():
            delete_session(token)
            return None
    except Exception:
        pass
    return row["username"]


def delete_session(token: str) -> None:
    conn = _conn()
    conn.execute("DELETE FROM sessions WHERE token=?", (token,))
    conn.commit()

"""
MongoDB-backed persistence for NEXMOVE (alternative to db.py's SQLite backend).

Implements the exact same function names/signatures as db.py, so app.py
never needs to know which backend is active -- see storage.py, which picks
one of these two modules based on an environment variable.

SETUP (do this before using this backend):
  1. pip install pymongo   (add "pymongo" to requirements.txt)
  2. Create a free cluster at https://www.mongodb.com/cloud/atlas/register
  3. In Atlas: Database Access -> add a database user + password.
     Network Access -> add your server's IP (or 0.0.0.0/0 while testing).
  4. Copy your connection string from Atlas ("Connect" -> "Drivers"), e.g.:
       mongodb+srv://<user>:<password>@cluster0.xxxxx.mongodb.net/?retryWrites=true&w=majority
  5. Set it as an environment variable (never hardcode it in source):
       export NEXMOVE_MONGODB_URI="mongodb+srv://...."
       export NEXMOVE_DB_BACKEND="mongodb"
     (On Streamlit Community Cloud: put both in the app's "Secrets" panel.)

NOTE ON TESTING: this file was written against the documented pymongo API
and mirrors the SQLite backend's behavior/semantics exactly, but it has NOT
been exercised against a live Atlas cluster in this environment (no network
access here). Test it against your own cluster before relying on it in
production -- see the bottom of this file for a quick self-test script.
"""
from __future__ import annotations

import hashlib
import os
import secrets
from datetime import datetime, timedelta
from typing import Any, Dict, List, Optional

from pymongo import MongoClient, ASCENDING
from pymongo.errors import ConnectionFailure

ADMIN_ROLE = "admin"
EMPLOYEE_ROLE = "employee"
SESSION_TTL_DAYS = 14

_client: Optional[MongoClient] = None
_db = None


def _now() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def _password_hash(password: str) -> str:
    return hashlib.sha256(password.encode("utf-8")).hexdigest()


def _get_db():
    global _client, _db
    if _db is not None:
        return _db
    uri = os.environ.get("NEXMOVE_MONGODB_URI")
    if not uri:
        raise RuntimeError(
            "NEXMOVE_MONGODB_URI environment variable is not set. "
            "Set it to your MongoDB Atlas connection string before using the mongodb backend."
        )
    _client = MongoClient(uri, serverSelectionTimeoutMS=8000)
    try:
        _client.admin.command("ping")  # fail fast with a clear error if the URI/network/auth is wrong
    except ConnectionFailure as e:
        raise RuntimeError(f"Could not connect to MongoDB: {e}") from e
    _db = _client.get_database("nexmove")
    return _db


def init_db() -> None:
    d = _get_db()
    d.users.create_index([("username", ASCENDING)], unique=True)
    d.email_accounts.create_index([("owner_username", ASCENDING), ("email", ASCENDING)], unique=True)
    d.email_counters.create_index([("email", ASCENDING)], unique=True)
    d.campaigns.create_index([("campaign_id", ASCENDING)], unique=True)
    d.send_logs.create_index([("employee_username", ASCENDING)])
    d.sessions.create_index([("token", ASCENDING)], unique=True)
    d.sessions.create_index([("expires_at", ASCENDING)], expireAfterSeconds=0)  # Mongo auto-deletes expired sessions

    _migrate_from_legacy_json_if_empty(d)
    _seed_default_users_if_empty(d)


def _seed_default_users_if_empty(d) -> None:
    if d.users.count_documents({}) > 0:
        return
    defaults = [("admin123", "pass786", ADMIN_ROLE), ("Emily", "secure123", EMPLOYEE_ROLE), ("member2", "welcome2026", EMPLOYEE_ROLE)]
    for username, password, role in defaults:
        upsert_user({"username": username, "password_hash": _password_hash(password), "role": role, "active": True, "created_date": _now(), "updated_at": _now()})


def _migrate_from_legacy_json_if_empty(d) -> None:
    import json
    from pathlib import Path
    app_dir = Path(__file__).resolve().parent
    if d.users.count_documents({}) > 0:
        return
    users_file = app_dir / "users.json"
    data_file = app_dir / "user_data.json"
    if users_file.exists():
        try:
            raw = json.loads(users_file.read_text(encoding="utf-8"))
            for username, record in (raw or {}).items():
                if isinstance(record, dict):
                    upsert_user({
                        "username": str(record.get("username") or username).strip(),
                        "password_hash": record.get("password_hash") or _password_hash(str(record.get("password", ""))),
                        "role": (record.get("role") or EMPLOYEE_ROLE).lower(),
                        "active": bool(record.get("active", True)),
                        "created_date": record.get("created_date") or _now(),
                        "updated_at": record.get("updated_at") or _now(),
                    })
        except Exception:
            pass
    if data_file.exists():
        try:
            raw = json.loads(data_file.read_text(encoding="utf-8"))
            for username, accounts in (raw.get("user_emails_db") or {}).items():
                sync_email_accounts(username, accounts or [])
            for email, count in (raw.get("email_counters") or {}).items():
                set_email_counter(email, int(count or 0))
            for username, camps in (raw.get("campaigns") or {}).items():
                for c in camps or []:
                    if c.get("campaign_id"):
                        add_campaign(username, c)
            for username, logs in (raw.get("send_logs") or {}).items():
                for log in logs or []:
                    add_send_log(username, log)
        except Exception:
            pass


# ------------------------- USERS -------------------------

def get_all_users() -> Dict[str, Dict[str, Any]]:
    d = _get_db()
    return {u["username"]: {k: v for k, v in u.items() if k != "_id"} for u in d.users.find({})}


def upsert_user(user: Dict[str, Any]) -> None:
    d = _get_db()
    doc = {**user, "active": bool(user.get("active", True))}
    d.users.update_one({"username": doc["username"]}, {"$set": doc}, upsert=True)


def delete_user(username: str) -> None:
    d = _get_db()
    d.users.delete_one({"username": username})  # send_logs/campaigns intentionally kept for reporting history


def rename_user(old_username: str, new_username: str) -> None:
    d = _get_db()
    d.users.update_one({"username": old_username}, {"$set": {"username": new_username}})
    d.email_accounts.update_many({"owner_username": old_username}, {"$set": {"owner_username": new_username}})
    d.campaigns.update_many({"employee_username": old_username}, {"$set": {"employee_username": new_username}})
    d.send_logs.update_many({"employee_username": old_username}, {"$set": {"employee_username": new_username}})


# ------------------------- EMAIL ACCOUNTS -------------------------

def get_all_email_accounts() -> Dict[str, List[Dict[str, Any]]]:
    d = _get_db()
    grouped: Dict[str, List[Dict[str, Any]]] = {}
    for r in d.email_accounts.find({}).sort("_id", ASCENDING):
        grouped.setdefault(r["owner_username"], []).append(
            {"email": r["email"], "app_password": r["app_password"], "added_at": r.get("added_at"), "owner": r["owner_username"]}
        )
    return grouped


def sync_email_accounts(username: str, accounts: List[Dict[str, Any]]) -> None:
    d = _get_db()
    d.email_accounts.delete_many({"owner_username": username})
    if accounts:
        d.email_accounts.insert_many([
            {"owner_username": username, "email": a.get("email", ""), "app_password": a.get("app_password", ""), "added_at": a.get("added_at", _now())}
            for a in accounts
        ])


# ------------------------- EMAIL COUNTERS -------------------------

def get_email_counters() -> Dict[str, int]:
    d = _get_db()
    return {r["email"]: r["sent_count"] for r in d.email_counters.find({})}


def set_email_counter(email: str, value: int) -> None:
    d = _get_db()
    d.email_counters.update_one({"email": email}, {"$set": {"sent_count": int(value)}}, upsert=True)


def increment_email_counter(email: str, by: int = 1) -> None:
    d = _get_db()
    d.email_counters.update_one({"email": email}, {"$inc": {"sent_count": int(by)}}, upsert=True)


def delete_email_counter(email: str) -> None:
    d = _get_db()
    d.email_counters.delete_one({"email": email})


# ------------------------- CAMPAIGNS -------------------------

def get_campaigns_grouped() -> Dict[str, List[Dict[str, Any]]]:
    d = _get_db()
    grouped: Dict[str, List[Dict[str, Any]]] = {}
    for r in d.campaigns.find({}).sort("created_at", ASCENDING):
        r.pop("_id", None)
        grouped.setdefault(r["employee_username"], []).append(r)
    return grouped


def add_campaign(username: str, campaign: Dict[str, Any]) -> None:
    d = _get_db()
    doc = {
        "campaign_id": campaign.get("campaign_id"), "employee_username": username,
        "sender": campaign.get("sender"), "subject": campaign.get("subject"),
        "valid_leads": campaign.get("valid_leads", 0), "sent": campaign.get("sent", 0),
        "failed": campaign.get("failed", 0), "removed_invalid_or_duplicate": campaign.get("removed_invalid_or_duplicate", 0),
        "status": campaign.get("status"), "created_at": campaign.get("created_at", _now()),
    }
    d.campaigns.update_one({"campaign_id": doc["campaign_id"]}, {"$set": doc}, upsert=True)


def update_campaign_status(campaign_id: str, status: str, sent: int, failed: int) -> None:
    d = _get_db()
    d.campaigns.update_one({"campaign_id": campaign_id}, {"$set": {"status": status, "sent": sent, "failed": failed}})


# ------------------------- SEND LOGS / ACTIVITY -------------------------

def get_send_logs_grouped() -> Dict[str, List[Dict[str, Any]]]:
    d = _get_db()
    grouped: Dict[str, List[Dict[str, Any]]] = {}
    for r in d.send_logs.find({}).sort("_id", ASCENDING):
        r.pop("_id", None)
        grouped.setdefault(r["employee_username"], []).append(r)
    return grouped


def add_send_log(username: str, log: Dict[str, Any]) -> None:
    d = _get_db()
    d.send_logs.insert_one({
        "employee_username": username, "campaign_id": log.get("campaign_id", ""),
        "timestamp": log.get("timestamp", _now()), "sender": log.get("sender", ""),
        "recipient": log.get("recipient", ""), "subject": log.get("subject", ""),
        "status": log.get("status", ""), "error": log.get("error", ""),
    })


def get_activity_logs() -> List[Dict[str, Any]]:
    d = _get_db()
    rows = []
    for r in d.send_logs.find({}).sort("_id", ASCENDING):
        rows.append({
            "employee_username": r["employee_username"], "campaign_id": r.get("campaign_id", ""),
            "sender_email": r.get("sender", ""), "recipient_email": r.get("recipient", ""),
            "subject": r.get("subject", ""), "status": r.get("status", ""),
            "timestamp": r.get("timestamp", ""), "error": r.get("error", ""),
        })
    return rows


# ------------------------- SESSIONS -------------------------

def create_session(username: str) -> str:
    d = _get_db()
    token = secrets.token_urlsafe(32)
    d.sessions.insert_one({
        "token": token, "username": username, "created_at": _now(),
        "expires_at": datetime.now() + timedelta(days=SESSION_TTL_DAYS),  # native datetime, required by the TTL index
    })
    return token


def get_session_username(token: str) -> Optional[str]:
    if not token:
        return None
    d = _get_db()
    row = d.sessions.find_one({"token": token})
    if not row:
        return None
    return row["username"]


def delete_session(token: str) -> None:
    d = _get_db()
    d.sessions.delete_one({"token": token})


# ------------------------- SELF-TEST -------------------------
# Run directly (`python db_mongo.py`) after setting NEXMOVE_MONGODB_URI to
# sanity-check your connection string before wiring it into the full app.
if __name__ == "__main__":
    print("Connecting...")
    init_db()
    print("Connected. Users currently in the 'nexmove' database:")
    for uname, rec in get_all_users().items():
        print(" -", uname, rec.get("role"), "active" if rec.get("active") else "inactive")
    print("Self-test passed.")

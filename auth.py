import base64
import hashlib
import hmac
import json
import math
import os
import re
import secrets
import threading
import time
from datetime import datetime, timezone
from werkzeug.security import generate_password_hash, check_password_hash

from bundle import BASE_DIR
from game_settings import xp_to_level
from player import new_village, all_saves_uids, all_saves_info, load_saves, session as get_save_session, save_session

ACCOUNTS_FILE = os.path.join(BASE_DIR, "accounts.json")
SECRET_KEY_FILE = os.path.join(BASE_DIR, ".secret_key")
GOOGLE_OAUTH_FILE = os.path.join(BASE_DIR, "google_oauth.json")
MODERATOR_CONFIG_FILE = os.path.join(BASE_DIR, "moderator_config.json")
DEFAULT_MODERATOR_EMAILS = {"bryankeithmayor1@gmail.com"}

_auth_lock = threading.Lock()
_EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
_DISPLAY_NAME_RE = re.compile(r"^[A-Za-z0-9 _-]{2,32}$")

VERIFY_TTL_SECONDS = 24 * 3600
RESET_TTL_SECONDS = 30 * 60


def get_or_create_secret_key() -> bytes:
    """Load a persistent Flask secret key or create one on first run."""
    if os.path.exists(SECRET_KEY_FILE):
        with open(SECRET_KEY_FILE, "rb") as f:
            key = f.read()
            if len(key) >= 24:
                return key
    key = os.urandom(24)
    with open(SECRET_KEY_FILE, "wb") as f:
        f.write(key)
    return key


def get_google_oauth_config() -> tuple[str, str]:
    """Return (client_id, client_secret) from env vars or google_oauth.json."""
    client_id = os.environ.get("GOOGLE_CLIENT_ID", "").strip()
    client_secret = os.environ.get("GOOGLE_CLIENT_SECRET", "").strip()
    if client_id and client_secret:
        return client_id, client_secret

    if os.path.exists(GOOGLE_OAUTH_FILE):
        try:
            with open(GOOGLE_OAUTH_FILE, "r", encoding="utf-8") as f:
                data = json.load(f)
            return data.get("client_id", "").strip(), data.get("client_secret", "").strip()
        except Exception:
            return "", ""
    return "", ""


def is_google_oauth_enabled() -> bool:
    cid, csec = get_google_oauth_config()
    return bool(cid and csec)


def _load_accounts() -> dict:
    if not os.path.exists(ACCOUNTS_FILE):
        return {}
    with open(ACCOUNTS_FILE, "r", encoding="utf-8") as f:
        return json.load(f)


def _save_accounts(accounts: dict) -> None:
    tmp = ACCOUNTS_FILE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(accounts, f, indent=4)
    os.replace(tmp, ACCOUNTS_FILE)


def _is_farm_name_taken(accounts: dict, username: str) -> bool:
    target = username.strip().lower()
    if target == "acidcaos":
        return True
    if any((acc.get("username") or "").strip().lower() == target for acc in accounts.values()):
        return True
    return any((s.get("name") or "").strip().lower() == target for s in all_saves_info())


def register_user(email: str, username: str, password: str) -> tuple[str | None, str | None, str | None]:
    """Create a new unverified player account and dedicated farm, returning (uid, verify_token, error)."""
    email = (email or "").strip().lower()
    username = (username or "").strip()

    if not _EMAIL_RE.match(email):
        return None, None, "Please enter a valid email address."
    if not _DISPLAY_NAME_RE.match(username):
        return None, None, "Farm name must be 2-32 characters (letters, numbers, spaces, _ or -)."
    if not password or len(password) < 4:
        return None, None, "Password must be at least 4 characters."

    with _auth_lock:
        accounts = _load_accounts()
        if email in accounts:
            return None, None, "An account with this email already exists."
        if _is_farm_name_taken(accounts, username):
            return None, None, "That farm name is already taken. Please choose another."

        uid = new_village(name=username)
        verify_token = secrets.token_urlsafe(32)
        accounts[email] = {
            "email": email,
            "username": username,
            "uid": uid,
            "password_hash": generate_password_hash(password),
            "google_sub": None,
            "verified": False,
            "verify_token": verify_token,
            "verify_expires": int(time.time()) + VERIFY_TTL_SECONDS,
            "reset_token": None,
            "reset_expires": 0,
        }
        _save_accounts(accounts)
        return uid, verify_token, None


def verify_email_token(token: str) -> tuple[str | None, str | None]:
    """Verify a one-time email verification token. Returns (email, error)."""
    token = (token or "").strip()
    if not token:
        return None, "Invalid verification link."

    now = int(time.time())
    with _auth_lock:
        accounts = _load_accounts()
        for email, acc in accounts.items():
            if acc.get("verify_token") == token:
                if acc.get("verify_expires", 0) < now:
                    return None, "Verification link has expired. Please request a new one."
                acc["verified"] = True
                acc["verify_token"] = None
                acc["verify_expires"] = 0
                _save_accounts(accounts)
                return email, None
    return None, "Invalid or already used verification link."


def create_resend_verification_token(email: str) -> tuple[str | None, str | None]:
    """Issue a fresh verification token for an unverified account. Returns (token, error)."""
    email = (email or "").strip().lower()
    if not _EMAIL_RE.match(email):
        return None, "Please enter a valid email address."

    with _auth_lock:
        accounts = _load_accounts()
        acc = accounts.get(email)
        if not acc:
            return None, None  # Do not leak account existence
        if acc.get("verified"):
            return None, "This account is already verified. You can sign in."
        token = secrets.token_urlsafe(32)
        acc["verify_token"] = token
        acc["verify_expires"] = int(time.time()) + VERIFY_TTL_SECONDS
        _save_accounts(accounts)
        return token, None


def authenticate_user(email: str, password: str) -> tuple[str | None, str | None, bool]:
    """Verify email/password credentials and return (uid, error, needs_verification)."""
    email = (email or "").strip().lower()
    if not email or not password:
        return None, "Email and password are required.", False

    with _auth_lock:
        accounts = _load_accounts()
        account = accounts.get(email)

    if not account:
        return None, "Invalid email or password.", False
    if not account.get("password_hash"):
        return None, "This account uses Google Sign-In. Please log in with Google.", False
    if not check_password_hash(account["password_hash"], password):
        return None, "Invalid email or password.", False
    if not account.get("verified", False):
        return None, "Please verify your email address before playing.", True

    uid = account["uid"]
    standing_err = check_account_standing(uid)
    if standing_err:
        return None, standing_err, False

    if uid not in all_saves_uids():
        load_saves()
        if uid not in all_saves_uids():
            return None, "Farm save file for this account was not found.", False

    return uid, None, False


def authenticate_google_user(email: str, google_sub: str, display_name: str) -> tuple[str | None, str | None]:
    """Log in or auto-register a player via verified Google account."""
    email = (email or "").strip().lower()
    if not _EMAIL_RE.match(email) or not google_sub:
        return None, "Google account did not provide a valid email."

    clean_name = re.sub(r"[^A-Za-z0-9 _-]", "", (display_name or "").strip())[:32]
    if len(clean_name) < 2:
        clean_name = re.sub(r"[^A-Za-z0-9_-]", "", email.split("@")[0])[:32] or "Farmer"

    with _auth_lock:
        accounts = _load_accounts()
        account = accounts.get(email)

        if account:
            existing_sub = account.get("google_sub")
            if existing_sub and existing_sub != google_sub:
                return None, "This email is linked to a different Google account."
            changed = False
            if not existing_sub:
                account["google_sub"] = google_sub
                changed = True
            if not account.get("verified"):
                account["verified"] = True
                account["verify_token"] = None
                account["verify_expires"] = 0
                changed = True
            if changed:
                _save_accounts(accounts)
            uid = account["uid"]
        else:
            unique_name = clean_name
            if _is_farm_name_taken(accounts, unique_name):
                suffix = f"_{secrets.token_hex(2)}"
                unique_name = f"{clean_name[:32 - len(suffix)]}{suffix}"
            uid = new_village(name=unique_name)
            accounts[email] = {
                "email": email,
                "username": unique_name,
                "uid": uid,
                "password_hash": None,
                "google_sub": google_sub,
                "verified": True,
                "verify_token": None,
                "verify_expires": 0,
                "reset_token": None,
                "reset_expires": 0,
            }
            _save_accounts(accounts)

    standing_err = check_account_standing(uid)
    if standing_err:
        return None, standing_err

    if uid not in all_saves_uids():
        load_saves()
        if uid not in all_saves_uids():
            return None, "Farm save file for this account was not found."

    return uid, None


def create_password_reset_token(email: str) -> str | None:
    """Create a 30-minute one-time password reset token if the account exists."""
    email = (email or "").strip().lower()
    if not _EMAIL_RE.match(email):
        return None

    with _auth_lock:
        accounts = _load_accounts()
        acc = accounts.get(email)
        if not acc:
            return None
        token = secrets.token_urlsafe(32)
        acc["reset_token"] = token
        acc["reset_expires"] = int(time.time()) + RESET_TTL_SECONDS
        _save_accounts(accounts)
        return token


def reset_password_with_token(token: str, new_password: str) -> tuple[str | None, str | None]:
    """Reset password using a valid one-time reset token. Returns (email, error)."""
    token = (token or "").strip()
    if not token:
        return None, "Invalid reset link."
    if not new_password or len(new_password) < 4:
        return None, "Password must be at least 4 characters."

    now = int(time.time())
    with _auth_lock:
        accounts = _load_accounts()
        for email, acc in accounts.items():
            if acc.get("reset_token") == token:
                if acc.get("reset_expires", 0) < now:
                    return None, "Reset link has expired. Please request a new one."
                acc["password_hash"] = generate_password_hash(new_password)
                acc["verified"] = True
                acc["verify_token"] = None
                acc["verify_expires"] = 0
                acc["reset_token"] = None
                acc["reset_expires"] = 0
                _save_accounts(accounts)
                return email, None
    return None, "Invalid or already used reset link."


def find_accounts_by_farm_name(farm_name: str) -> list[dict]:
    """Return matching account records for a given farm name (case-insensitive)."""
    target = (farm_name or "").strip().lower()
    if not target:
        return []
    with _auth_lock:
        accounts = _load_accounts()
        return [
            {"email": acc["email"], "username": acc.get("username", "Farmer")}
            for acc in accounts.values()
            if (acc.get("username") or "").strip().lower() == target
        ]


# Moderator & Account Standing Helpers

def get_moderator_emails() -> set[str]:
    """Return lowercase set of authorized moderator emails."""
    env_val = os.environ.get("MODERATOR_EMAILS", "").strip()
    if env_val:
        return {e.strip().lower() for e in env_val.split(",") if e.strip()}
    if os.path.exists(MODERATOR_CONFIG_FILE):
        try:
            with open(MODERATOR_CONFIG_FILE, "r", encoding="utf-8") as f:
                data = json.load(f)
            emails = {str(e).strip().lower() for e in data.get("emails", []) if str(e).strip()}
            if emails:
                return emails
        except Exception:
            pass
    return set(DEFAULT_MODERATOR_EMAILS)


def is_moderator_uid(uid: str | None) -> bool:
    """Return True only if uid belongs to a verified, active moderator email."""
    if not uid:
        return False
    mods = get_moderator_emails()
    with _auth_lock:
        accounts = _load_accounts()
        for email, acc in accounts.items():
            if acc.get("uid") == uid:
                return (
                    email.lower() in mods
                    and bool(acc.get("verified", False))
                    and acc.get("status", "active") == "active"
                )
    return False


def check_account_standing(uid: str) -> str | None:
    """Return an error string if the account is banned or currently suspended, else None."""
    now = int(time.time())
    with _auth_lock:
        accounts = _load_accounts()
        for acc in accounts.values():
            if acc.get("uid") != uid:
                continue
            status = acc.get("status", "active")
            if status == "banned":
                reason = (acc.get("ban_reason") or "").strip()
                return f"Your account has been banned.{' Reason: ' + reason if reason else ''}"
            if status == "suspended":
                until = int(acc.get("suspended_until") or 0)
                if until > now:
                    dt_str = datetime.fromtimestamp(until, tz=timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
                    reason = (acc.get("ban_reason") or "").strip()
                    return (
                        f"Your account is suspended until {dt_str}."
                        f"{' Reason: ' + reason if reason else ''}"
                    )
                # Suspension expired -> auto-reactivate
                acc["status"] = "active"
                acc["suspended_until"] = 0
                acc["ban_reason"] = ""
                _save_accounts(accounts)
                return None
    return None


def set_account_status(uid: str, action: str, reason: str = "", suspend_hours: int = 24) -> tuple[bool, str]:
    """Ban, suspend, or reactivate an account by UID."""
    uid = (uid or "").strip()
    reason = (reason or "").strip()[:200]
    with _auth_lock:
        accounts = _load_accounts()
        for email, acc in accounts.items():
            if acc.get("uid") == uid:
                if action == "ban":
                    if email.lower() in get_moderator_emails():
                        return False, "Cannot ban the moderator account."
                    acc["status"] = "banned"
                    acc["suspended_until"] = 0
                    acc["ban_reason"] = reason
                    _save_accounts(accounts)
                    return True, f"Banned {acc.get('username')} ({email})."
                if action == "suspend":
                    if email.lower() in get_moderator_emails():
                        return False, "Cannot suspend the moderator account."
                    hours = max(1, min(int(suspend_hours or 24), 8760))
                    acc["status"] = "suspended"
                    acc["suspended_until"] = int(time.time()) + hours * 3600
                    acc["ban_reason"] = reason
                    _save_accounts(accounts)
                    return True, f"Suspended {acc.get('username')} ({email}) for {hours}h."
                if action == "activate":
                    acc["status"] = "active"
                    acc["suspended_until"] = 0
                    acc["ban_reason"] = ""
                    _save_accounts(accounts)
                    return True, f"Restored {acc.get('username')} ({email}) to active."
                return False, "Unknown moderation action."
    return False, "Account not found."


def adjust_player_currency(uid: str, gold_delta: int = 0, cash_delta: int = 0) -> tuple[bool, str]:
    """Add or subtract coins (gold) and FV Cash (cash) for a player and save immediately."""
    save = get_save_session(uid)
    if save is None:
        load_saves()
        save = get_save_session(uid)
    if save is None:
        return False, "Player farm save not found."

    player = save["userInfo"]["player"]
    new_gold = max(0, int(player.get("gold") or 0) + int(gold_delta))
    new_cash = max(0, int(player.get("cash") or 0) + int(cash_delta))
    player["gold"] = new_gold
    player["cash"] = new_cash
    save_session(uid)
    name = save["userInfo"].get("attr", {}).get("name", uid)
    return True, f"Updated {name}: Coins = {new_gold:,}, FV Cash = {new_cash:,}."


def list_users_paginated(query: str = "", page: int = 1, per_page: int = 10) -> dict:
    """Return searchable, paginated user list combining accounts.json and farm saves."""
    if not all_saves_uids():
        load_saves()
    q = (query or "").strip().lower()
    now = int(time.time())

    with _auth_lock:
        accounts = _load_accounts()
        rows = []
        changed = False
        for email, acc in accounts.items():
            uid = acc.get("uid", "")
            status = acc.get("status", "active")
            until = int(acc.get("suspended_until") or 0)
            if status == "suspended" and until <= now:
                acc["status"] = "active"
                acc["suspended_until"] = 0
                acc["ban_reason"] = ""
                status = "active"
                until = 0
                changed = True

            save = get_save_session(uid)
            player = save["userInfo"]["player"] if save else {}
            xp = int(player.get("xp") or 0)
            gold = int(player.get("gold") or 0)
            cash = int(player.get("cash") or 0)
            farm_name = (
                save["userInfo"].get("attr", {}).get("name")
                if save
                else acc.get("username", "Farmer")
            )
            until_str = (
                datetime.fromtimestamp(until, tz=timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
                if status == "suspended" and until > now
                else ""
            )

            row = {
                "uid": uid,
                "email": email,
                "farm_name": farm_name,
                "verified": bool(acc.get("verified", False)),
                "status": status,
                "suspended_until_str": until_str,
                "ban_reason": acc.get("ban_reason") or "",
                "xp": xp,
                "level": xp_to_level(xp),
                "gold": gold,
                "cash": cash,
                "is_mod": email.lower() in get_moderator_emails(),
            }
            if not q or (
                q in email.lower()
                or q in farm_name.lower()
                or q in uid.lower()
                or q in status.lower()
            ):
                rows.append(row)
        if changed:
            _save_accounts(accounts)

    rows.sort(key=lambda r: (0 if r["is_mod"] else 1, r["farm_name"].lower()))
    total = len(rows)
    per_page = max(1, min(int(per_page), 50))
    total_pages = max(1, math.ceil(total / per_page))
    page = max(1, min(int(page), total_pages))
    start = (page - 1) * per_page
    return {
        "users": rows[start : start + per_page],
        "total": total,
        "page": page,
        "per_page": per_page,
        "total_pages": total_pages,
        "query": query,
    }


def create_launcher_token(uid: str, ttl_seconds: int = 30 * 24 * 3600) -> str:
    """Create an HMAC-SHA256 signed session token for the desktop launcher."""
    exp = int(time.time()) + ttl_seconds
    payload = f"{uid}.{exp}".encode("utf-8")
    sig = hmac.new(get_or_create_secret_key(), payload, hashlib.sha256).hexdigest()
    raw = f"{uid}.{exp}.{sig}".encode("utf-8")
    return base64.urlsafe_b64encode(raw).decode("ascii")


def verify_launcher_token(token: str) -> str | None:
    """Verify a desktop launcher token and return uid if valid and account is in good standing."""
    try:
        decoded = base64.urlsafe_b64decode((token or "").encode("ascii")).decode("utf-8")
        uid, exp_str, sig = decoded.split(".", 2)
        exp = int(exp_str)
    except Exception:
        return None
    if exp < int(time.time()):
        return None
    payload = f"{uid}.{exp}".encode("utf-8")
    expected_sig = hmac.new(get_or_create_secret_key(), payload, hashlib.sha256).hexdigest()
    if not hmac.compare_digest(sig, expected_sig):
        return None
    if check_account_standing(uid):
        return None
    if uid not in all_saves_uids():
        load_saves()
        if uid not in all_saves_uids():
            return None
    return uid


def get_account_summary_by_uid(uid: str) -> dict | None:
    """Return user summary dict for the launcher UI."""
    if get_save_session(uid) is None:
        load_saves()
    with _auth_lock:
        accounts = _load_accounts()
        for email, acc in accounts.items():
            if acc.get("uid") == uid:
                save = get_save_session(uid)
                player = save["userInfo"]["player"] if save else {}
                xp = int(player.get("xp") or 0)
                return {
                    "uid": uid,
                    "email": email,
                    "farm_name": (
                        save["userInfo"].get("attr", {}).get("name")
                        if save
                        else acc.get("username", "Farmer")
                    ),
                    "xp": xp,
                    "level": xp_to_level(xp),
                    "gold": int(player.get("gold") or 0),
                    "cash": int(player.get("cash") or 0),
                    "is_moderator": (
                        email.lower() in get_moderator_emails()
                        and bool(acc.get("verified", False))
                        and acc.get("status", "active") == "active"
                    ),
                }
    return None

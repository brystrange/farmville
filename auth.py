import json
import os
import re
import secrets
import threading
import time
from werkzeug.security import generate_password_hash, check_password_hash

from bundle import BASE_DIR
from player import new_village, all_saves_uids, all_saves_info, load_saves

ACCOUNTS_FILE = os.path.join(BASE_DIR, "accounts.json")
SECRET_KEY_FILE = os.path.join(BASE_DIR, ".secret_key")
GOOGLE_OAUTH_FILE = os.path.join(BASE_DIR, "google_oauth.json")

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

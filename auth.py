import json
import os
import re
import threading
from werkzeug.security import generate_password_hash, check_password_hash

from bundle import BASE_DIR
from player import new_village, all_saves_uids, load_saves

ACCOUNTS_FILE = os.path.join(BASE_DIR, "accounts.json")
SECRET_KEY_FILE = os.path.join(BASE_DIR, ".secret_key")
GOOGLE_OAUTH_FILE = os.path.join(BASE_DIR, "google_oauth.json")

_auth_lock = threading.Lock()
_EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
_DISPLAY_NAME_RE = re.compile(r"^[A-Za-z0-9 _-]{2,32}$")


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


def register_user(email: str, username: str, password: str) -> tuple[str | None, str | None]:
    """Create a new player account by email and dedicated farm, returning (uid, error)."""
    email = (email or "").strip().lower()
    username = (username or "").strip()

    if not _EMAIL_RE.match(email):
        return None, "Please enter a valid email address."
    if not _DISPLAY_NAME_RE.match(username):
        return None, "Farm/display name must be 2-32 characters (letters, numbers, spaces, _ or -)."
    if not password or len(password) < 4:
        return None, "Password must be at least 4 characters."

    with _auth_lock:
        accounts = _load_accounts()
        if email in accounts:
            return None, "An account with this email already exists."

        uid = new_village(name=username)
        accounts[email] = {
            "email": email,
            "username": username,
            "uid": uid,
            "password_hash": generate_password_hash(password),
            "google_sub": None,
        }
        _save_accounts(accounts)
        return uid, None


def authenticate_user(email: str, password: str) -> tuple[str | None, str | None]:
    """Verify email/password credentials and return (uid, error)."""
    email = (email or "").strip().lower()
    if not email or not password:
        return None, "Email and password are required."

    with _auth_lock:
        accounts = _load_accounts()
        account = accounts.get(email)

    if not account:
        return None, "Invalid email or password."
    if not account.get("password_hash"):
        return None, "This account uses Google Sign-In. Please log in with Google."
    if not check_password_hash(account["password_hash"], password):
        return None, "Invalid email or password."

    uid = account["uid"]
    if uid not in all_saves_uids():
        load_saves()
        if uid not in all_saves_uids():
            return None, "Farm save file for this account was not found."

    return uid, None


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
            if not existing_sub:
                account["google_sub"] = google_sub
                _save_accounts(accounts)
            uid = account["uid"]
        else:
            uid = new_village(name=clean_name)
            accounts[email] = {
                "email": email,
                "username": clean_name,
                "uid": uid,
                "password_hash": None,
                "google_sub": google_sub,
            }
            _save_accounts(accounts)

    if uid not in all_saves_uids():
        load_saves()
        if uid not in all_saves_uids():
            return None, "Farm save file for this account was not found."

    return uid, None

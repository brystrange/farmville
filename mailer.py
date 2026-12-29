import json
import os
import smtplib
from email.message import EmailMessage

from bundle import BASE_DIR

SMTP_CONFIG_FILE = os.path.join(BASE_DIR, "smtp_config.json")


def get_smtp_config() -> dict | None:
    """Load SMTP settings from env vars or smtp_config.json."""
    host = os.environ.get("SMTP_HOST", "").strip()
    port = os.environ.get("SMTP_PORT", "").strip()
    user = os.environ.get("SMTP_USER", "").strip()
    password = os.environ.get("SMTP_PASSWORD", "").strip()
    sender = os.environ.get("SMTP_FROM", "").strip() or user
    use_tls = os.environ.get("SMTP_USE_TLS", "true").strip().lower() in ("1", "true", "yes")

    if host and user and password:
        return {
            "host": host,
            "port": int(port) if port else 587,
            "user": user,
            "password": password,
            "from": sender,
            "use_tls": use_tls,
        }

    if os.path.exists(SMTP_CONFIG_FILE):
        try:
            with open(SMTP_CONFIG_FILE, "r", encoding="utf-8") as f:
                data = json.load(f)
            if data.get("host") and data.get("user") and data.get("password"):
                return {
                    "host": data["host"].strip(),
                    "port": int(data.get("port", 587)),
                    "user": data["user"].strip(),
                    "password": data["password"],
                    "from": (data.get("from") or data["user"]).strip(),
                    "use_tls": bool(data.get("use_tls", True)),
                }
        except Exception:
            return None
    return None


def send_email(to_email: str, subject: str, body: str) -> tuple[bool, str | None]:
    """Send a plain-text email via configured SMTP. Returns (ok, error)."""
    cfg = get_smtp_config()
    if not cfg:
        return False, "Email delivery is not configured on this server (smtp_config.json missing)."

    msg = EmailMessage()
    msg["From"] = cfg["from"]
    msg["To"] = to_email
    msg["Subject"] = subject
    msg.set_content(body)

    try:
        if cfg["port"] == 465 and not cfg["use_tls"]:
            with smtplib.SMTP_SSL(cfg["host"], cfg["port"], timeout=15) as server:
                server.login(cfg["user"], cfg["password"])
                server.send_message(msg)
        else:
            with smtplib.SMTP(cfg["host"], cfg["port"], timeout=15) as server:
                if cfg["use_tls"]:
                    server.starttls()
                server.login(cfg["user"], cfg["password"])
                server.send_message(msg)
        return True, None
    except Exception as e:
        print(f"[!] Failed to send email to {to_email}: {e}")
        return False, "Could not send email. Please try again later."

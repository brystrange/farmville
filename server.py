print (" [+] Loading basics...")
import os
import sys
import gzip
import json
import secrets
import argparse
import mimetypes
import threading
from collections import OrderedDict
from datetime import timedelta
from urllib.parse import urlencode

# Parsed before anything heavy loads, so --help/bad args answer immediately
_argparser = argparse.ArgumentParser(description="FarmVille Server")
_argparser.add_argument("--host", "--ip", dest="host", default="127.0.0.1", help="Host/IP address to bind to (default: 127.0.0.1)")
_argparser.add_argument("--port", dest="port", type=int, default=5500, help="Port to listen on (default: 5500)")
_argparser.add_argument("--public-url", dest="public_url", default=None, help="URL the client reaches the server at, e.g. when behind a reverse proxy (default: http://<host>:<port>)")
_args = _argparser.parse_args()

if os.name == 'nt':
    os.system("color")
    os.system("title FarmVille Server")
else:
    import sys
    sys.stdout.write("\x1b]2;FarmVille Server\x07")

from assets import check_assets
print(" [+] Loading assets...")
check_assets()

print (" [+] Loading game settings...")
from game_settings import load_game_settings
load_game_settings()

print(" [+] Loading items...")
from items import load_items
load_items()

print(" [+] Loading quests...")
from quests import load_quests
load_quests()

print(" [+] Loading avatar config...")
from avatar import load_avatar
load_avatar()

print (" [+] Loading players...")
from player import load_saves, load_static_villages, all_saves_info, all_saves_uids, save_info, new_village, social_network_friends
load_saves()
print (" [+] Loading static villages...")
load_static_villages()

print (" [+] Loading server...")
import requests
from flask import Flask, render_template, send_from_directory, request, Response, redirect, session, jsonify
from flask.debughelpers import attach_enctype_error_multidict
from werkzeug.utils import safe_join
from pyamf import remoting
import pyamf

import commands
import auth
import firestore_avatar
import mailer
import social
from engine import timestamp_now
from version import version_name
from bundle import BASE_DIR, ASSETS_DIR, EMBEDS_DIR, ASSETHASH_DIR, PATCHED_ASSETS_DIR, TEMPLATES_DIR, XML_DIR, DOWNLOADS_DIR, UNHANDLED_LOG
from player import save_session, session as player_session

BIND_HOST = _args.host
BIND_PORT = _args.port
PUBLIC_URL = (_args.public_url or f"http://{BIND_HOST}:{BIND_PORT}").rstrip("/")

def _request_base_url() -> str:
    url = request.url_root.rstrip("/")
    proto = request.headers.get("X-Forwarded-Proto", "").split(",")[0].strip().lower()
    if not proto and "https" in request.headers.get("CF-Visitor", "").lower():
        proto = "https"
    if proto == "https" and url.startswith("http://"):
        url = "https://" + url[len("http://"):]
    return url

def _public_base_url() -> str:
    if _args.public_url:
        return _args.public_url.rstrip("/")
    return request.url_root.rstrip("/")

def _play_redirect(use_ruffle: bool):
    return redirect("/ruffle.html" if use_ruffle else "/play.html")

app: Flask = Flask(__name__)
app.config["SEND_FILE_MAX_AGE_DEFAULT"] = 31536000
app.permanent_session_lifetime = timedelta(days=30)

_STATIC_CACHE_PREFIXES = ("/assets/", "/embeds/", "/xml/", "/assethash/", "/img/", "/css/")
_COMPRESSIBLE_PREFIXES = ("text/", "application/json", "application/javascript", "application/xml", "image/svg+xml")

@app.after_request
def add_performance_cache_headers(resp: Response) -> Response:
    if resp.status_code in (200, 304) and request.path.startswith(_STATIC_CACHE_PREFIXES) and "Cache-Control" not in resp.headers:
        resp.headers["Cache-Control"] = "public, max-age=31536000, immutable"
    if (
        resp.status_code == 200
        and not resp.direct_passthrough
        and "Content-Encoding" not in resp.headers
        and "gzip" in request.headers.get("Accept-Encoding", "").lower()
        and any((resp.mimetype or "").startswith(p) for p in _COMPRESSIBLE_PREFIXES)
    ):
        data = resp.get_data()
        if len(data) > 1024:
            compressed = gzip.compress(data, compresslevel=5)
            if len(compressed) < len(data):
                resp.set_data(compressed)
                resp.headers["Content-Encoding"] = "gzip"
                resp.headers["Content-Length"] = str(len(compressed))
                resp.headers["Vary"] = "Accept-Encoding"
    return resp

print (" [+] Configuring server routes...")

# Templates

def _launcher_path() -> str:
    for name in ("FBGameLauncher.exe", "fbclassicHub.exe", "ZyngaGamesLauncher.exe"):
        p = os.path.join(DOWNLOADS_DIR, name)
        if os.path.exists(p):
            return p
    return os.path.join(DOWNLOADS_DIR, "FBGameLauncher.exe")

def _launcher_available() -> bool:
    return os.path.exists(_launcher_path())

def _launcher_size_mb() -> str:
    if not _launcher_available():
        return "0"
    return f"{os.path.getsize(_launcher_path()) / (1024 * 1024):.1f}"

def _is_desktop_launcher() -> bool:
    ua = request.headers.get("User-Agent", "")
    return ("fbclassicHub" in ua) or ("ZyngaGamesLauncher" in ua) or ("Basilisk" in ua)

@app.context_processor
def inject_launcher_status():
    return {"launcher_available": _launcher_available() and not _is_desktop_launcher()}

@app.route("/download/FBGameLauncher.exe", methods=['GET'])
@app.route("/download/fbclassicHub.exe", methods=['GET'])
@app.route("/download/ZyngaGamesLauncher.exe", methods=['GET'])
def download_launcher():
    if not _launcher_available():
        return Response("Desktop launcher is not built on this server yet.", status=404)
    path = _launcher_path()
    return send_from_directory(
        DOWNLOADS_DIR,
        os.path.basename(path),
        as_attachment=True,
        download_name="FBGameLauncher.exe",
    )

LANDING_PAGE_URL = os.environ.get("LANDING_PAGE_URL", "https://fbclassic2009.web.app/").strip()

@app.route("/", methods=['GET', 'POST'])
def login():
    google_enabled = auth.is_google_oauth_enabled()
    if request.method == 'GET':
        if not _is_desktop_launcher():
            return redirect(LANDING_PAGE_URL)
        if request.args.get('switch') != '1' and session.get('UID') in all_saves_uids():
            return _play_redirect(use_ruffle=False)
        return render_template("login.html", version=version_name, google_enabled=google_enabled)

    session.pop('UID', default=None)
    email = request.form.get('email', '')
    password = request.form.get('password', '')
    uid, error, needs_verification = auth.authenticate_user(email, password)
    if error:
        return render_template(
            "login.html",
            version=version_name,
            error=error,
            unverified_email=(email if needs_verification else ""),
            google_enabled=google_enabled,
        ), 401
    use_ruffle = (request.form.get('RUFFLE') == '1')
    session.permanent = True
    session['UID'] = uid
    session['USE_RUFFLE'] = use_ruffle
    print("[LOGIN] EMAIL:", email, "UID:", uid)
    return _play_redirect(use_ruffle)

@app.route("/register", methods=['POST'])
def register():
    session.pop('UID', default=None)
    load_saves()
    google_enabled = auth.is_google_oauth_enabled()
    email = request.form.get('email', '')
    username = request.form.get('username', '')
    password = request.form.get('password', '')
    confirm_password = request.form.get('confirm_password', '')
    if password != confirm_password:
        return render_template("login.html", version=version_name, register_error="Passwords do not match.", google_enabled=google_enabled), 400
    uid, verify_token, error = auth.register_user(email, username, password)
    if error:
        return render_template("login.html", version=version_name, register_error=error, google_enabled=google_enabled), 400

    verify_url = f"{_public_base_url()}/verify?token={verify_token}"
    ok, mail_err = mailer.send_email(
        email.strip().lower(),
        "Verify your FarmVille account",
        (
            f"Welcome to FarmVille, {username.strip()}!\n\n"
            f"Please verify your email address once before playing by opening this link:\n"
            f"{verify_url}\n\n"
            f"This link expires in 24 hours."
        ),
    )
    print("[REGISTER] EMAIL:", email, "UID:", uid, "MAIL_SENT:", ok)
    if not ok:
        return render_template(
            "login.html",
            version=version_name,
            error=f"Account created, but verification email could not be sent: {mail_err}",
            unverified_email=email.strip().lower(),
            google_enabled=google_enabled,
        ), 500

    return render_template(
        "login.html",
        version=version_name,
        notice="Account created! Please check your email and click the verification link before signing in.",
        google_enabled=google_enabled,
    )

@app.route("/verify", methods=['GET'])
def verify_email():
    token = request.args.get('token', '')
    email, error = auth.verify_email_token(token)
    if error:
        return render_template("verify.html", error=error), 400
    print("[VERIFY] EMAIL:", email)
    return render_template(
        "verify.html",
        notice="Your email is verified! You can now sign in and play.",
    )

@app.route("/resend-verification", methods=['POST'])
def resend_verification():
    google_enabled = auth.is_google_oauth_enabled()
    email = request.form.get('email', '').strip().lower()
    token, error = auth.create_resend_verification_token(email)
    if error:
        return render_template("login.html", version=version_name, error=error, google_enabled=google_enabled), 400
    if token:
        verify_url = f"{_public_base_url()}/verify?token={token}"
        ok, mail_err = mailer.send_email(
            email,
            "Verify your FarmVille account",
            f"Click this link to verify your FarmVille account:\n{verify_url}\n\nThis link expires in 24 hours.",
        )
        if not ok:
            return render_template("login.html", version=version_name, error=mail_err, unverified_email=email, google_enabled=google_enabled), 500
    return render_template(
        "login.html",
        version=version_name,
        notice="If an unverified account exists for that email, a new verification link has been sent.",
        google_enabled=google_enabled,
    )

@app.route("/forgot-password", methods=['POST'])
def forgot_password():
    google_enabled = auth.is_google_oauth_enabled()
    email = request.form.get('email', '').strip().lower()
    token = auth.create_password_reset_token(email)
    if token:
        reset_url = f"{_public_base_url()}/reset-password?token={token}"
        ok, mail_err = mailer.send_email(
            email,
            "Reset your FarmVille password",
            (
                f"We received a request to reset your FarmVille password.\n\n"
                f"Open this link to choose a new password (valid for 30 minutes):\n"
                f"{reset_url}\n\n"
                f"If you did not request this, you can ignore this email."
            ),
        )
        if not ok:
            return render_template("login.html", version=version_name, recovery_error=mail_err, google_enabled=google_enabled), 500
    return render_template(
        "login.html",
        version=version_name,
        notice="If an account exists for that email, a password reset link has been sent.",
        google_enabled=google_enabled,
    )

@app.route("/reset-password", methods=['GET', 'POST'])
def reset_password():
    google_enabled = auth.is_google_oauth_enabled()
    if request.method == 'GET':
        token = request.args.get('token', '')
        return render_template("reset_password.html", token=token)

    token = request.form.get('token', '')
    password = request.form.get('password', '')
    confirm_password = request.form.get('confirm_password', '')
    if password != confirm_password:
        return render_template("reset_password.html", token=token, error="Passwords do not match."), 400
    email, error = auth.reset_password_with_token(token, password)
    if error:
        return render_template("reset_password.html", token=token, error=error), 400
    print("[RESET PASSWORD] EMAIL:", email)
    return render_template(
        "login.html",
        version=version_name,
        notice="Your password has been reset. You can now sign in.",
        google_enabled=google_enabled,
    )

@app.route("/forgot-email", methods=['POST'])
def forgot_email():
    google_enabled = auth.is_google_oauth_enabled()
    farm_name = request.form.get('farm_name', '').strip()
    matches = auth.find_accounts_by_farm_name(farm_name)
    for acc in matches:
        ok, mail_err = mailer.send_email(
            acc["email"],
            "Your FarmVille Account Email",
            (
                f"Hello {acc['username']},\n\n"
                f"You requested a reminder of the email address registered to your farm '{acc['username']}'.\n"
                f"Your login email is: {acc['email']}\n\n"
                f"Sign in at: {_public_base_url()}/"
            ),
        )
        if not ok:
            return render_template("login.html", version=version_name, recovery_error=mail_err, google_enabled=google_enabled), 500
    return render_template(
        "login.html",
        version=version_name,
        notice="If a farm with that name exists, your registered email has been sent to that inbox.",
        google_enabled=google_enabled,
    )

@app.route("/quickplay", methods=['POST', 'GET'])
def quickplay():
    load_saves()
    uid = session.get('UID')
    if not uid or uid not in all_saves_uids():
        uid = new_village(name="Farmer")
        session['UID'] = uid
    use_ruffle = (request.values.get('RUFFLE') == '1')
    session.permanent = True
    session['USE_RUFFLE'] = use_ruffle
    return _play_redirect(use_ruffle)

@app.route("/auth/google", methods=['GET'])
def auth_google():
    client_id, _ = auth.get_google_oauth_config()
    if not client_id:
        return render_template("login.html", version=version_name, error="Google Sign-In is not configured on this server.", google_enabled=False), 503
    state = secrets.token_urlsafe(24)
    session['oauth_state'] = state
    session['oauth_ruffle'] = ('ruffle' in request.args)
    params = urlencode({
        "client_id": client_id,
        "redirect_uri": f"{_public_base_url()}/auth/google/callback",
        "response_type": "code",
        "scope": "openid email profile",
        "state": state,
        "prompt": "select_account",
    })
    return redirect(f"https://accounts.google.com/o/oauth2/v2/auth?{params}")

@app.route("/auth/google/callback", methods=['GET'])
def auth_google_callback():
    google_enabled = auth.is_google_oauth_enabled()
    expected_state = session.pop('oauth_state', None)
    use_ruffle = session.pop('oauth_ruffle', False)
    if not expected_state or request.args.get('state') != expected_state:
        return render_template("login.html", version=version_name, error="Invalid Google OAuth state.", google_enabled=google_enabled), 400
    code = request.args.get('code')
    if not code:
        return render_template("login.html", version=version_name, error="Google Sign-In was cancelled or failed.", google_enabled=google_enabled), 400

    client_id, client_secret = auth.get_google_oauth_config()
    try:
        token_resp = requests.post(
            "https://oauth2.googleapis.com/token",
            data={
                "code": code,
                "client_id": client_id,
                "client_secret": client_secret,
                "redirect_uri": f"{_public_base_url()}/auth/google/callback",
                "grant_type": "authorization_code",
            },
            timeout=10,
        )
        token_resp.raise_for_status()
        access_token = token_resp.json().get("access_token")
        user_resp = requests.get(
            "https://www.googleapis.com/oauth2/v3/userinfo",
            headers={"Authorization": f"Bearer {access_token}"},
            timeout=10,
        )
        user_resp.raise_for_status()
        info = user_resp.json()
    except requests.RequestException as e:
        print(f"[!] Google OAuth error: {e}")
        return render_template("login.html", version=version_name, error="Failed to verify Google login.", google_enabled=google_enabled), 502

    if not info.get("email_verified"):
        return render_template("login.html", version=version_name, error="Your Google email is not verified.", google_enabled=google_enabled), 403

    uid, error = auth.authenticate_google_user(info.get("email", ""), info.get("sub", ""), info.get("name", ""))
    if error:
        return render_template("login.html", version=version_name, error=error, google_enabled=google_enabled), 400

    session['UID'] = uid
    print("[GOOGLE LOGIN] EMAIL:", info.get("email"), "UID:", uid)
    return redirect("/ruffle.html" if use_ruffle else "/play.html")

@app.route("/logout", methods=['GET'])
def logout():
    session.pop('UID', default=None)
    if _is_desktop_launcher():
        resp = Response(
            "<!doctype html><html><head><meta charset='utf-8'>"
            "<title>FBGameLauncher: Menu</title>"
            "<style>body{font-family:Tahoma,Arial,sans-serif;background:#f7f7f7;color:#333;text-align:center;padding-top:80px;}"
            ".box{display:inline-block;background:#fff;border:1px solid #bdc7d8;padding:24px 32px;}"
            "h2{color:#3b5998;margin:0 0 10px;font-size:18px;}</style>"
            "<script>try{window.close();}catch(e){}</script></head>"
            "<body><div class='box'><h2>Returning to Game Menu...</h2>"
            "<p>You have been logged out of this game. Click <b>&lt; Menu</b> at the top-left to return to the Game Menu.</p>"
            "</div></body></html>",
            mimetype="text/html",
        )
        resp.headers["Cache-Control"] = "no-store, no-cache, must-revalidate, max-age=0"
        return resp
    return redirect("/")

@app.route("/play.html", methods=['GET'])
def play():
    if 'UID' not in session:
        return redirect("/")
    
    if session['UID'] not in all_saves_uids():
        return redirect("/")

    UID = session['UID']
    standing_err = auth.check_account_standing(UID)
    if standing_err:
        session.pop('UID', default=None)
        return render_template("login.html", version=version_name, error=standing_err, google_enabled=auth.is_google_oauth_enabled()), 403

    print("[PLAY] UID:", UID)
    return render_template("play.html", 
        version=version_name,
        base_url=_request_base_url(),
        server_time=timestamp_now(),
        debug="true",
        is_moderator=auth.is_moderator_uid(UID),
        user={
            "uid": UID,
            "name": save_info(UID)["name"],
            # Served to getUserInfo()'s pic_square/pic_big - see player.profile_pic()
            "profilePic": save_info(UID)["profilePic"]
        },
        save_info=save_info(UID),
        # Served to the client's getFriendData()/getAppFriendIds() JS hooks - see player.social_network_friends()
        friends=social_network_friends(UID)
    )

@app.route("/ruffle.html", methods=['GET'])
def play_ruffle():
    if 'UID' not in session:
        return redirect("/")

    if session['UID'] not in all_saves_uids():
        return redirect("/")

    UID = session['UID']
    standing_err = auth.check_account_standing(UID)
    if standing_err:
        session.pop('UID', default=None)
        return render_template("login.html", version=version_name, error=standing_err, google_enabled=auth.is_google_oauth_enabled()), 403

    print("[PLAY_RUFFLE] UID:", UID)
    return render_template("ruffle.html",
        version=version_name,
        base_url=_request_base_url(),
        server_time=timestamp_now(),
        debug="true",
        user={
            "uid": UID,
            "name": save_info(UID)["name"],
            # Served to getUserInfo()'s pic_square/pic_big - see player.profile_pic()
            "profilePic": save_info(UID)["profilePic"]
        },
        save_info=save_info(UID),
        # Served to the client's getFriendData()/getAppFriendIds() JS hooks - see player.social_network_friends()
        friends=social_network_friends(UID)
    )

@app.route("/health", methods=['GET'])
def health():
    return jsonify({"status": "ok", "version": version_name})

@app.route("/api/my-xp", methods=['GET'])
def api_my_xp():
    uid = session.get("UID")
    if not uid or uid not in all_saves_uids():
        return jsonify({"ok": False}), 401
    return jsonify({"ok": True, "xp": save_info(uid)["xp"]})

@app.route("/api/social/state", methods=['GET'])
def api_social_state():
    uid = session.get("UID")
    if not uid or uid not in all_saves_uids():
        return jsonify({"ok": False, "error": "Not logged in."}), 401
    reqs = social.list_requests_for_user(uid)
    fdata = social.list_friend_data(uid)
    return jsonify({
        "ok": True,
        "incoming": reqs["incoming"],
        "outgoing": reqs["outgoing"],
        "unread_count": reqs["unread_count"] + len(fdata["incoming_friend_requests"]),
        "neighbors": social.get_neighbors_for_user(uid),
        "friends": fdata["friends"],
        "incoming_friend_requests": fdata["incoming_friend_requests"],
        "discover_players": fdata["discover_players"],
        "catalog": social.get_giftable_catalog(),
    })

@app.route("/api/social/friend-request", methods=['POST'])
def api_social_friend_request():
    uid = session.get("UID")
    if not uid or uid not in all_saves_uids():
        return jsonify({"ok": False, "error": "Not logged in."}), 401
    data = request.get_json(silent=True) or {}
    ok, msg = social.send_friend_request(uid, str(data.get("to_uid") or ""))
    if not ok:
        return jsonify({"ok": False, "error": msg}), 400
    return jsonify({"ok": True, "message": msg})

@app.route("/api/social/friend-respond", methods=['POST'])
def api_social_friend_respond():
    uid = session.get("UID")
    if not uid or uid not in all_saves_uids():
        return jsonify({"ok": False, "error": "Not logged in."}), 401
    data = request.get_json(silent=True) or {}
    ok, msg = social.respond_friend_request(uid, str(data.get("request_id") or ""), bool(data.get("accept", True)))
    if not ok:
        return jsonify({"ok": False, "error": msg}), 400
    return jsonify({"ok": True, "message": msg})

@app.route("/api/social/friend-remove", methods=['POST'])
def api_social_friend_remove():
    uid = session.get("UID")
    if not uid or uid not in all_saves_uids():
        return jsonify({"ok": False, "error": "Not logged in."}), 401
    data = request.get_json(silent=True) or {}
    ok, msg = social.remove_friend(uid, str(data.get("friend_uid") or ""))
    if not ok:
        return jsonify({"ok": False, "error": msg}), 400
    return jsonify({"ok": True, "message": msg})

@app.route("/api/social/request", methods=['POST'])
def api_social_request():
    uid = session.get("UID")
    if not uid or uid not in all_saves_uids():
        return jsonify({"ok": False, "error": "Not logged in."}), 401
    data = request.get_json(silent=True) or {}
    ok, res = social.create_help_request(
        from_uid=uid,
        item_name=data.get("item_name"),
        item_code=data.get("item_code"),
        to_uids=data.get("to_uids") or [],
        message=data.get("message") or "",
    )
    if not ok:
        return jsonify({"ok": False, "error": res}), 400
    return jsonify({"ok": True, "request": res})

@app.route("/api/social/fulfill", methods=['POST'])
def api_social_fulfill():
    uid = session.get("UID")
    if not uid or uid not in all_saves_uids():
        return jsonify({"ok": False, "error": "Not logged in."}), 401
    data = request.get_json(silent=True) or {}
    ok, msg = social.fulfill_help_request(uid, str(data.get("request_id") or ""))
    if not ok:
        return jsonify({"ok": False, "error": msg}), 400
    return jsonify({"ok": True, "message": msg})

@app.route("/api/social/dismiss", methods=['POST'])
def api_social_dismiss():
    uid = session.get("UID")
    if not uid or uid not in all_saves_uids():
        return jsonify({"ok": False, "error": "Not logged in."}), 401
    data = request.get_json(silent=True) or {}
    ok, msg = social.dismiss_help_request(uid, str(data.get("request_id") or ""))
    if not ok:
        return jsonify({"ok": False, "error": msg}), 400
    return jsonify({"ok": True, "message": msg})

@app.route("/api/social/send-gift", methods=['POST'])
def api_social_send_gift():
    uid = session.get("UID")
    if not uid or uid not in all_saves_uids():
        return jsonify({"ok": False, "error": "Not logged in."}), 401
    data = request.get_json(silent=True) or {}
    to_uids = data.get("to_uids")
    if not isinstance(to_uids, list):
        single = str(data.get("to_uid") or "").strip()
        to_uids = [single] if single else []
    ok, msg = social.send_direct_gifts(
        sender_uid=uid,
        to_uids=to_uids,
        item_name=data.get("item_name"),
        item_code=data.get("item_code"),
    )
    if not ok:
        return jsonify({"ok": False, "error": msg}), 400
    return jsonify({"ok": True, "message": msg})

@app.route("/api/avatar/<uid>", methods=['GET'])
def api_get_avatar(uid):
    res = firestore_avatar.get_avatar_bytes(str(uid))
    if res is not None:
        raw_bytes, ct = res
        return Response(raw_bytes, mimetype=ct, headers={"Cache-Control": "no-cache"})
    return send_from_directory(os.path.join(TEMPLATES_DIR, "img", "profile"), "unk.48.png", mimetype="image/png")

@app.route("/api/avatar", methods=['POST'])
def api_upload_avatar():
    uid = None
    auth_hdr = request.headers.get("Authorization", "")
    if auth_hdr.startswith("Bearer "):
        uid = auth.verify_launcher_token(auth_hdr[7:].strip())
    if not uid:
        uid = session.get("UID")
    if not uid or uid not in all_saves_uids():
        return jsonify({"ok": False, "error": "Not logged in."}), 401

    raw_bytes = b""
    content_type = "image/png"
    if "file" in request.files:
        f = request.files["file"]
        raw_bytes = f.read()
        content_type = f.mimetype or "image/png"
    else:
        data = request.get_json(silent=True) or {}
        b64 = data.get("image_base64") or ""
        content_type = data.get("content_type") or "image/png"
        if b64:
            import base64
            if "," in b64 and b64.startswith("data:"):
                b64 = b64.split(",", 1)[1]
            try:
                raw_bytes = base64.b64decode(b64)
            except Exception:
                return jsonify({"ok": False, "error": "Invalid base64 image."}), 400

    ok, msg, ver = firestore_avatar.save_avatar(uid, raw_bytes, content_type)
    if not ok:
        return jsonify({"ok": False, "error": msg}), 400

    avatar_url = f"/api/avatar/{uid}?v={ver}"
    save = player_session(uid)
    if save:
        save.setdefault("userInfo", {}).setdefault("attr", {})["profilePic"] = avatar_url
        save_session(uid)
    return jsonify({"ok": True, "message": msg, "avatar_url": avatar_url})

# Desktop Launcher JSON API & Handoff

@app.route("/api/login", methods=['POST'])
def api_login():
    data = request.get_json(silent=True) or {}
    email = data.get("email", "")
    password = data.get("password", "")
    uid, error, needs_verification = auth.authenticate_user(email, password)
    if error:
        return jsonify({
            "ok": False,
            "error": error,
            "needs_verification": needs_verification,
            "email": email.strip().lower() if needs_verification else "",
        }), 401
    token = auth.create_launcher_token(uid)
    user = auth.get_account_summary_by_uid(uid)
    if user is not None:
        user["avatar_url"] = save_info(uid)["profilePic"]
    return jsonify({"ok": True, "token": token, "user": user})

@app.route("/api/register", methods=['POST'])
def api_register():
    load_saves()
    data = request.get_json(silent=True) or {}
    email = data.get("email", "")
    username = data.get("username", "")
    password = data.get("password", "")
    confirm_password = data.get("confirm_password", "")
    if password != confirm_password:
        return jsonify({"ok": False, "error": "Passwords do not match."}), 400
    uid, verify_token, error = auth.register_user(email, username, password)
    if error:
        return jsonify({"ok": False, "error": error}), 400

    verify_url = f"{_public_base_url()}/verify?token={verify_token}"
    ok, mail_err = mailer.send_email(
        email.strip().lower(),
        "Verify your FarmVille account",
        (
            f"Welcome to FarmVille, {username.strip()}!\n\n"
            f"Please verify your email address once before playing by opening this link:\n"
            f"{verify_url}\n\n"
            f"This link expires in 24 hours."
        ),
    )
    if not ok:
        return jsonify({
            "ok": False,
            "error": f"Account created, but verification email could not be sent: {mail_err}",
            "needs_verification": True,
            "email": email.strip().lower(),
        }), 500
    return jsonify({
        "ok": True,
        "message": "Account created! Check your email and click the verification link, then sign in.",
    })

@app.route("/api/resend-verification", methods=['POST'])
def api_resend_verification():
    data = request.get_json(silent=True) or {}
    email = data.get("email", "").strip().lower()
    token, error = auth.create_resend_verification_token(email)
    if error:
        return jsonify({"ok": False, "error": error}), 400
    if token:
        verify_url = f"{_public_base_url()}/verify?token={token}"
        ok, mail_err = mailer.send_email(
            email,
            "Verify your FarmVille account",
            f"Click this link to verify your FarmVille account:\n{verify_url}\n\nThis link expires in 24 hours.",
        )
        if not ok:
            return jsonify({"ok": False, "error": mail_err}), 500
    return jsonify({
        "ok": True,
        "message": "If an unverified account exists for that email, a new verification link has been sent.",
    })

@app.route("/api/forgot-password", methods=['POST'])
def api_forgot_password():
    data = request.get_json(silent=True) or {}
    email = data.get("email", "").strip().lower()
    token = auth.create_password_reset_token(email)
    if token:
        reset_url = f"{_public_base_url()}/reset-password?token={token}"
        ok, mail_err = mailer.send_email(
            email,
            "Reset your FarmVille password",
            (
                f"We received a request to reset your FarmVille password.\n\n"
                f"Open this link to choose a new password (valid for 30 minutes):\n"
                f"{reset_url}\n\n"
                f"If you did not request this, you can ignore this email."
            ),
        )
        if not ok:
            return jsonify({"ok": False, "error": mail_err}), 500
    return jsonify({
        "ok": True,
        "message": "If an account exists for that email, a password reset link has been sent.",
    })

@app.route("/api/forgot-email", methods=['POST'])
def api_forgot_email():
    data = request.get_json(silent=True) or {}
    farm_name = data.get("farm_name", "").strip()
    matches = auth.find_accounts_by_farm_name(farm_name)
    for acc in matches:
        ok, mail_err = mailer.send_email(
            acc["email"],
            "Your FarmVille Account Email",
            (
                f"Hello {acc['username']},\n\n"
                f"You requested a reminder of the email address registered to your farm '{acc['username']}'.\n"
                f"Your login email is: {acc['email']}"
            ),
        )
        if not ok:
            return jsonify({"ok": False, "error": mail_err}), 500
    return jsonify({
        "ok": True,
        "message": "If a farm with that name exists, your registered email has been sent to that inbox.",
    })

@app.route("/api/session", methods=['POST'])
def api_session():
    data = request.get_json(silent=True) or {}
    token = data.get("token", "")
    uid = auth.verify_launcher_token(token)
    if not uid:
        return jsonify({"ok": False, "error": "Session expired. Please sign in again."}), 401
    user = auth.get_account_summary_by_uid(uid)
    if not user:
        return jsonify({"ok": False, "error": "Account not found."}), 401
    return jsonify({"ok": True, "user": user})

@app.route("/launcher-play", methods=['GET'])
def launcher_play():
    token = request.args.get("token", "")
    next_path = request.args.get("next", "/play.html")
    if next_path not in ("/play.html", "/mod"):
        next_path = "/play.html"
    uid = auth.verify_launcher_token(token)
    if not uid:
        return render_template("login.html", version=version_name, error="Session expired. Please sign in again.", google_enabled=auth.is_google_oauth_enabled()), 401
    session.permanent = True
    session['UID'] = uid
    session['USE_RUFFLE'] = False
    if next_path == "/play.html":
        return play()
    return redirect(next_path)

@app.route("/mod", methods=['GET'])
def mod_panel():
    uid = session.get('UID')
    if not uid:
        return redirect("/")
    if not auth.is_moderator_uid(uid):
        return Response("Forbidden: Moderator access only.", status=403)

    q = request.args.get("q", "").strip()
    try:
        page = int(request.args.get("page", 1))
    except ValueError:
        page = 1
    data = auth.list_users_paginated(query=q, page=page, per_page=10)
    notice = request.args.get("notice", "")
    err = request.args.get("error", "")
    return render_template(
        "mod.html",
        version=version_name,
        notice=notice,
        error=err,
        **data,
    )

@app.route("/mod/action", methods=['POST'])
def mod_action():
    mod_uid = session.get('UID')
    if not mod_uid:
        return redirect("/")
    if not auth.is_moderator_uid(mod_uid):
        return Response("Forbidden: Moderator access only.", status=403)

    target_uid = request.form.get("uid", "").strip()
    action = request.form.get("action", "").strip()
    q = request.form.get("q", "").strip()
    page = request.form.get("page", "1").strip()

    if action in ("ban", "suspend", "activate"):
        reason = request.form.get("reason", "")
        try:
            hours = int(request.form.get("hours") or 24)
        except ValueError:
            hours = 24
        ok, msg = auth.set_account_status(target_uid, action, reason=reason, suspend_hours=hours)
    elif action == "currency":
        try:
            gold_delta = int(request.form.get("gold_delta") or 0)
            cash_delta = int(request.form.get("cash_delta") or 0)
        except ValueError:
            ok, msg = False, "Coins and FV Cash amounts must be whole numbers."
        else:
            ok, msg = auth.adjust_player_currency(target_uid, gold_delta=gold_delta, cash_delta=cash_delta)
    else:
        ok, msg = False, "Invalid action."

    param_key = "notice" if ok else "error"
    return redirect(f"/mod?{urlencode({'q': q, 'page': page, param_key: msg})}")

@app.route("/new.html")
def new():
    return redirect("/")

@app.route("/img/<path:path>", methods=['GET'])
def img(path):
    return send_from_directory(TEMPLATES_DIR + "/img", path)

# client ref.: src/Engine/Classes/ResourceLoader.as (m_context.checkPolicyFile = true)
# Every LoadingManager.loadFromUrl() request demands a crossdomain.xml from the url's host, which no modern
# CDN serves - so Flash fails a remote image with a SecurityError before it even requests it. This re-serves
# an arbitrary url from our own origin (which does serve a policy file), so a profile picture can point
# anywhere. See player.profile_pic(), which rewrites remote urls to /proxy?url=<urlencoded>.
_proxy_cache = {}
PROXY_CACHE_MAX_ENTRIES = 64

@app.route("/proxy", methods=['GET'])
def proxy():
    url = request.args.get("url", "")
    if not url.startswith(("http://", "https://")):
        return Response("Only http(s) urls can be proxied.", status=400)
    if url not in _proxy_cache:
        try:
            response = requests.get(url, timeout=10)
            response.raise_for_status()
        except requests.RequestException as e:
            print(f"[!] Proxy could not fetch {url}: {e}")
            return Response("Could not fetch the requested url.", status=502)
        if len(_proxy_cache) >= PROXY_CACHE_MAX_ENTRIES:
            _proxy_cache.clear()
        _proxy_cache[url] = (response.headers.get("Content-Type", "application/octet-stream"), response.content)
    content_type, content = _proxy_cache[url]
    return Response(content, mimetype=content_type)

@app.route("/css/<path:path>")
def css(path):
    return send_from_directory(TEMPLATES_DIR + "/css", path)

@app.route("/crossdomain.xml", methods=['GET'])
def crossdomain():
    return send_from_directory(TEMPLATES_DIR, "crossdomain.xml")

# Static endpoints

@app.route("/embeds/Flash/v855097-855094/FV_Preloader.swf", methods=['GET'])
def patched_preloader():
    return send_from_directory(PATCHED_ASSETS_DIR, "FV_Preloader_mod.swf")

@app.route("/embeds/<path:path>", methods=['GET'])
def embeds(path):
    return send_from_directory(EMBEDS_DIR, path)

@app.route("/assethash/<path:path>", methods=['GET'])
def assethash_path(path):
    return send_from_directory(ASSETHASH_DIR, path, mimetype="application/x-amf")

@app.route("/xml/<path:path>", methods=['GET'])
def xml(path):
    lower = path.lower()
    if lower.endswith(".swf"):
        mt = "application/x-shockwave-flash"
    elif lower.endswith(".amf") or lower.endswith(".amf.gz"):
        mt = "application/octet-stream"
    else:
        mt = "text/xml"
    return send_from_directory(XML_DIR, path, mimetype=mt)

@app.route("/assets/Environment/grass_themeBackground_7.swf", methods=['GET'])
def stub_grass_themeBackground_7():
    return send_from_directory(ASSETS_DIR, "Environment/df0a488eac94bee5d6eca26fd6114603.swf", mimetype='text/xml')

@app.route("/assets/Environment/grass_themeBackground_8.25.swf", methods=['GET'])
def stub_grass_themeBackground_825():
    return send_from_directory(ASSETS_DIR, "Environment/df0a488eac94bee5d6eca26fd6114603.swf", mimetype='text/xml')

_EMPTY_SWF = b"FWS\x0a\x11\x00\x00\x00\x00\x00\x18\x01\x00\x40\x00\x00\x00"

@app.route("/assets/hud/IndicatorArrows/<path:filename>", methods=['GET'])
def stub_new_goal_arrows(filename):
    if "NewGoal" in filename or filename == "f503352989e678d00d21f7885a23a6b1.swf":
        resp = Response(_EMPTY_SWF, mimetype="application/x-shockwave-flash")
        resp.headers["Cache-Control"] = "no-store, max-age=0"
        return resp
    return assets(f"hud/IndicatorArrows/{filename}")

_ARBORIST_BUILT_ICONS = {
    "0": "buildings/248ea7b6fa6e54c8a568f8ea80ef0632.png",
    "1": "buildings/24ef0a31407dde8550d4af4cdd204da3.png",
    "2": "buildings/0e2237dfebd7aff7f0a9934d01732e1a.png",
    "3": "buildings/afe6a85688cbb3e70d37d515d5793529.png",
    "4": "buildings/3fd2729446ab7a4fb5d6a5419360b9df.png",
    "5": "buildings/3dacfbaac6713446910dc0a8a0e46e80.png",
    "6": "buildings/d2f3973f9144da575bc2f7eaba4d1289.png",
}

@app.route("/assets/buildings/building_arboristbuildable_built_<lvl>_icon.png", methods=['GET'])
def alias_arborist_built_icon(lvl):
    rel = _ARBORIST_BUILT_ICONS.get(lvl, _ARBORIST_BUILT_ICONS["1"])
    return send_from_directory(ASSETS_DIR, rel, mimetype="image/png")

@app.route("/assets/decorations/toolbar32x32.png", methods=['GET'])
def toolbar32x32():
    return send_from_directory(ASSETS_DIR, "promo_bar/8c22dd1b08e3909a073485e7fa956758.png", mimetype='image/png')

_ASSETS_ROOT_REAL = os.path.realpath(ASSETS_DIR)
_asset_cache: OrderedDict[str, tuple[bytes, str]] = OrderedDict()
_asset_cache_bytes = 0
_asset_cache_lock = threading.Lock()
_ASSET_CACHE_MAX_BYTES = 128 * 1024 * 1024
_ASSET_CACHE_MAX_FILE = 512 * 1024

_ASSETHASH_REL_MAP: dict[str, str] | None = None
_ASSETHASH_LOCK = threading.Lock()
_TRANSPARENT_1X1_PNG = (
    b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01"
    b"\x08\x06\x00\x00\x00\x1f\x15\xc4\x89\x00\x00\x00\x0bIDATx\x9cc`\x00"
    b"\x02\x00\x00\x05\x00\x01z^\xab?\x00\x00\x00\x00IEND\xaeB`\x82"
)

def _get_assethash_rel_map() -> dict[str, str]:
    global _ASSETHASH_REL_MAP
    if _ASSETHASH_REL_MAP is not None:
        return _ASSETHASH_REL_MAP
    with _ASSETHASH_LOCK:
        if _ASSETHASH_REL_MAP is not None:
            return _ASSETHASH_REL_MAP
        mapping: dict[str, str] = {}
        try:
            import zlib
            ah_path = os.path.join(ASSETHASH_DIR, "v9", "assethash.master.amf.gz")
            if os.path.isfile(ah_path):
                raw = zlib.decompress(open(ah_path, "rb").read())
                master = pyamf.get_decoder(pyamf.AMF3, raw).readElement()
                for top_k, sub in master.items():
                    if isinstance(sub, dict):
                        for rel, h in sub.items():
                            rel_dir = os.path.dirname(rel)
                            ext = os.path.splitext(rel)[1]
                            hashed_rel = f"{top_k}/{rel_dir}/{h}{ext}" if rel_dir else f"{top_k}/{h}{ext}"
                            mapping[f"{top_k}/{rel}".replace("//", "/")] = hashed_rel
        except Exception as exc:
            print(f"[!] Failed to load assethash map: {exc}")
        _ASSETHASH_REL_MAP = mapping
        return _ASSETHASH_REL_MAP

def _resolve_missing_asset(path: str) -> str | None:
    ah = _get_assethash_rel_map()
    candidates = [path]
    if path.startswith("buildings/building_") and path.endswith("_icon.png"):
        stem = path[len("buildings/building_"):-len("_icon.png")]
        candidates.extend([
            f"buildings/{stem}_icon.png",
            f"buildings/bldg_{stem}_icon.png",
        ])
        if "_built_" in stem:
            base, lvl = stem.rsplit("_built_", 1)
            candidates.extend([
                f"buildings/{base}_{lvl}_icon.png",
                f"buildings/bldg_{base}_{lvl}_icon.png",
                f"buildings/{base}_icon.png",
            ])
        elif "_" in stem:
            base, lvl = stem.rsplit("_", 1)
            if lvl.isdigit():
                candidates.extend([
                    f"buildings/{base}_built_{lvl}_icon.png",
                    f"buildings/{base}_icon.png",
                    f"buildings/{base}_built_6_icon.png",
                    f"buildings/{base}_built_1_icon.png",
                ])
    for cand in candidates:
        mapped = ah.get(cand)
        if mapped:
            fp = os.path.realpath(os.path.join(_ASSETS_ROOT_REAL, mapped))
            if fp.startswith(_ASSETS_ROOT_REAL + os.sep) and os.path.isfile(fp):
                return fp
    return None

@app.route("/assets/<path:path>", methods=['GET'])
def assets(path):
    global _asset_cache_bytes
    with _asset_cache_lock:
        cached = _asset_cache.get(path)
        if cached is not None:
            _asset_cache.move_to_end(path)
            data, mime = cached
            return Response(data, mimetype=mime)

    full_path = os.path.realpath(os.path.join(_ASSETS_ROOT_REAL, path))
    if not (full_path == _ASSETS_ROOT_REAL or full_path.startswith(_ASSETS_ROOT_REAL + os.sep)):
        return Response("Forbidden", status=403)
    if not os.path.isfile(full_path):
        resolved = _resolve_missing_asset(path)
        if resolved:
            full_path = resolved
        elif path.startswith("buildings/building_") and path.endswith("_icon.png"):
            return Response(_TRANSPARENT_1X1_PNG, mimetype="image/png")
        else:
            return Response("Not found", status=404)

    try:
        size = os.path.getsize(full_path)
    except OSError:
        return Response("Not found", status=404)

    if size <= _ASSET_CACHE_MAX_FILE:
        try:
            with open(full_path, "rb") as f:
                data = f.read()
            mime = mimetypes.guess_type(full_path)[0] or "application/octet-stream"
            with _asset_cache_lock:
                if path not in _asset_cache:
                    while _asset_cache_bytes + len(data) > _ASSET_CACHE_MAX_BYTES and _asset_cache:
                        _, (old_data, _) = _asset_cache.popitem(last=False)
                        _asset_cache_bytes -= len(old_data)
                    _asset_cache[path] = (data, mime)
                    _asset_cache_bytes += len(data)
            return Response(data, mimetype=mime)
        except OSError:
            pass

    return send_from_directory(ASSETS_DIR, path)

@app.route("/masterysigns/v1/masterysign_items.amf.gz", methods=['GET'])
def stub_masterysign_items():
    # Return empty gzipped response for mastery signs (feature unavailable)
    # Prevents config load error when masterysign data isn't available
    import gzip
    import io
    gzipped = io.BytesIO()
    with gzip.GzipFile(fileobj=gzipped, mode='wb') as gz:
        gz.write(b'')
    gzipped.seek(0)
    return Response(gzipped.read(), mimetype='application/x-amf', headers={'Content-Encoding': 'gzip'})

# Dynamic endpoints

@app.route("/report_exception.php", methods=['POST'])
def report_exception():
    raw_data = request.form.get("data", "")
    if raw_data:
        try:
            err_obj = json.loads(raw_data)
            print(f"[!] Flash Exception: {err_obj.get('errorType')}: {err_obj.get('errorMessage')} | {err_obj.get('stackTrace') or err_obj.get('message') or raw_data[:300]}")
        except Exception:
            print("[!] Flash Exception:", raw_data[:300])
    return "{}"

@app.route("/record_stats.php", methods=['POST'])
def record_stats():
    return "{}"

@app.route("/report_log.php", methods=['POST'])
def report_log():
    return "{}"

@app.route("/cb.php", methods=['POST'])
def cb():
    print("[+] Callback:", request.data.decode("utf-8"))
    return "{}"

@app.route("/sn_app_url/index.php", methods=['GET'])
def sn_app_url_index():
    ref = request.args.get("ref")
    ooscode = request.args.get("ooscode")
    oosfunc = request.args.get("oosfunc")
    oosmsg = request.args.get("oosmsg")
    print("[!] Reported Error:", ref ,":", ooscode, oosfunc, oosmsg)
    return redirect("/")

def _json_safe(obj):
    # pyamf request params can contain AMF-specific types (ASObject, ByteArray,
    # Undefined, dates, ...) that json.dumps doesn't know how to serialize.
    # Recurse through dict/list/tuple and fall back to str() for anything else.
    if isinstance(obj, dict):
        return {str(k): _json_safe(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple)):
        return [_json_safe(v) for v in obj]
    if obj is None or isinstance(obj, (str, int, float, bool)):
        return obj
    return str(obj)

def log_unhandled_command(function_name, params) -> None:
    # Used to prioritize which Service.method branches to implement next -
    # see TODO.md. One JSON object per line (JSON Lines) so it's easy to
    # tally the most frequent unhandled calls later.
    entry = {
        "timestamp": timestamp_now(),
        "functionName": function_name,
        "params": _json_safe(params),
    }
    try:
        with open(UNHANDLED_LOG, 'a') as f:
            f.write(json.dumps(entry) + "\n")
    except Exception as e:
        print(f"[!] Failed to write to unhandled.log: {e}")

_READONLY_GATEWAY_CALLS = frozenset({
    "FriendSetService.getBatchFriendSetData",
    "WorldService.loadNeighborWorld",
    "WorldService.getGifts",
    "NeighborActionService.getVisitGiftW2W",
    "LonelyAnimalFriendSetService.getLonelyAnimalFriendSetData",
    "LonelyAnimalFriendSetService.getLonelyAnimalFriendSetProgress",
    "LeaderboardService.getBatchFriendLists",
    "FVV10AnniversaryBirthdayCardService.getGiftForUser",
    "UserService.onGiveRetentionItem",
    "PresentService.receiveAllPresents",
    "PigoService.getGameSettings",
    "WatchToEarnRewardGrantService.getUserZid",
    "WatchToEarnRewardGrantService.generateDailyTokens",
    "AutomatedMessagesService.scheduleChecks",
    "FarmQuestService.askForQuestItem",
    "FarmQuestService.recordQuestItemRequest",
    "GrowableContestService.updateAllInviteStates",
})

def _is_world_unlock_call(function_name: str) -> bool:
    parts = (function_name or "").split(".", 1)
    return (
        len(parts) == 2
        and parts[0].endswith("Service")
        and parts[1].startswith("unlock")
        and parts[1].endswith("World")
    )

@app.route("/flashservices/gateway.php", methods=['POST'])
def flashservices_gateway():
    try:
        return _flashservices_gateway_impl()
    except Exception as exc:
        import traceback
        tb = traceback.format_exc()
        print(f"[!] GATEWAY ERROR: {exc}\n{tb}")
        try:
            with open(os.path.join(BASE_DIR, "gateway_errors.log"), "a", encoding="utf-8") as gf:
                gf.write(f"=== {timestamp_now()} ===\n{tb}\n")
        except Exception:
            pass
        raise

def _flashservices_gateway_impl():
    resp_msg = remoting.decode(request.data)
    resps = []
    reqs = resp_msg.bodies[0][1].body[1]
    if isinstance(reqs, dict):
        reqs = [reqs[k] for k in sorted(reqs.keys(), key=int)]
    needs_save = False
    for reqq in reqs:
        params_preview = str(reqq['params'])
        if len(params_preview) > 160:
            params_preview = params_preview[:160] + "...]"
        print(f"[+] {reqq.functionName}: {params_preview}")
        if reqq.functionName not in _READONLY_GATEWAY_CALLS and not _is_world_unlock_call(reqq.functionName):
            needs_save = True
        UID = resp_msg.bodies[0][1].body[0]["uid"]
        if 'UID' not in session or session['UID'] != UID:
            return Response("Unauthorized", status=401)
        if auth.check_account_standing(UID):
            return Response("Forbidden", status=403)

        response = {
            "errorType": 0,
            "errorData": None,
            "isDST": 0,
            "sequenceNumber": reqq["sequence"],
            "worldTime": timestamp_now(),
            # client ref.: src/ZQuest/Managers/QuestManager.as (onTransactionComplete)
            # Filled in after the command ran, so a call that changes the quest list answers with the new one.
            "metadata": {
                "QuestComponent": [],
            },
            # "zySig": {
            #     "zy_user": resp_msg.bodies[0][1].body[0]["zy_user"],
            #     "zy_ts": timestamp_now(),
            #     "zy_session": resp_msg.bodies[0][1].body[0]["zy_session"]
            # },
            "data": None
        }

        if reqq.functionName == 'UserService.initUser':
            firstName = reqq['params'][0]
            timezoneOffset = reqq['params'][1]
            needsToLoadWorld = reqq['params'][2]
            flashControllerInit = reqq['params'][3]
            response["data"] = commands.init_user(UID)
            resps.append(response)

        elif reqq.functionName == 'UserService.postInit':
            response["data"] = commands.post_init_user(UID)
            resps.append(response)

        elif reqq.functionName == 'UserService.getMOTD':
            motd_seen_flag = reqq['params'][0]
            response["data"] = commands.get_motd(UID, motd_seen_flag)
            resps.append(response)

        elif reqq.functionName == 'FriendSetService.getBatchFriendSetData':
            # client ref.: src/Transactions/TBatchInitializeFriendSets.as (onComplete)
            # The response is indexed by friend-set code (result[friendSet.code].uids/.pending), so the
            # "nothing to hand back" answer is an empty map, not an empty list. Friend sets are not
            # modelled server-side: no set ever initializes, which only leaves each one at 0 friends
            # (nothing retries and nothing blocks on FriendSet.initialized).
            response["data"] = {}
            resps.append(response)
        
        elif reqq.functionName == 'UserService.r2InterstitialPostInit':
            response["data"] = {
                "r2InterstitialItems": [],
                "r2InterstitialFeedItems": [],
                "r2InterstitialMinigameIndex": [],
                "r2InterstitialTypeIndex": None,
                "r2InterstitialFriendCount": None
            }
            resps.append(response)
        
        elif reqq.functionName == 'FriendListService.getFriendsForR2FlashNeighborFlow':
            response["data"] = social.get_r2_flash_neighbors(UID)
            resps.append(response)

        elif reqq.functionName == 'GiftingService.getGiftNameList':
            response["data"] = social.get_flash_gift_name_list()
            resps.append(response)

        elif reqq.functionName == 'FriendListService.getFriendsForR2FreeGifts':
            response["data"] = social.get_r2_free_gift_friends(UID)
            resps.append(response)

        elif reqq.functionName == 'FriendListService.getIneligibleGiftRecipients':
            response["data"] = social.get_ineligible_gift_recipients(UID)
            resps.append(response)

        elif reqq.functionName == 'UserService.getAskItemFriends':
            params_list = reqq.get('params') or []
            tabs = params_list[3] if len(params_list) > 3 and isinstance(params_list[3], list) else ["SingleParts", "TripleParts"]
            ask_friends = social.get_r2_ask_friends(UID)
            response["data"] = {
                "requestedFriends": {str(t): ask_friends for t in tabs}
            }
            resps.append(response)

        elif reqq.functionName == 'FBRequestService.sendAskItemsRequest':
            response["data"] = {"success": True}
            resps.append(response)

        elif reqq.functionName == 'UserService.incrementActionCount':
            action = reqq['params'][0]
            commands.increment_action_count(UID, action)
            resps.append(response)
        
        elif reqq.functionName == 'UserService.setActionCount':
            action = reqq['params'][0]
            value = reqq['params'][1]
            commands.set_action_count(UID, action, value)
            resps.append(response)

        elif reqq.functionName == 'UserService.resetActionCount':
            action = reqq['params'][0]
            commands.reset_action_count(UID, action)
            resps.append(response)

        elif reqq.functionName == 'UserService.setSeenFlag':
            flag = reqq['params'][0]
            commands.set_seen_flag(UID, flag)
            resps.append(response)

        elif reqq.functionName == 'UserService.setItemFlag':
            flag = reqq['params'][0]
            value = reqq['params'][1]
            commands.set_item_flag(UID, flag, value)
            resps.append(response)

        elif reqq.functionName == 'SNPermissionsService.setSNExtendedPermissions':
            permissions = reqq['params'][0]
            commands.set_sn_extended_permissions(UID, permissions)
            resps.append(response)

        elif reqq.functionName == 'UserService.resetSystemNotifications':
            commands.reset_system_notifications(UID)
            resps.append(response)
        
        elif reqq.functionName == 'UserContentService.onCreateImage':
            name = reqq['params'][0]
            png_b64 = reqq['params'][1]
            image_type = reqq['params'][2]
            if name == "avatar_appearance":
                commands.set_avatar_appearance(UID, name, png_b64, image_type)
            resps.append(response)

        elif reqq.functionName == 'AvatarService.saveAvatar':
            customization_data = reqq['params'][0]
            gender = reqq['params'][1]
            commands.save_avatar(UID, customization_data, gender)
            resps.append(response)

        elif reqq.functionName == 'AvatarService.buyAvatarItem':
            item_id = reqq['params'][0]
            commands.buy_avatar_item(UID, item_id)
            resps.append(response)

        elif reqq.functionName == 'UserService.saveOptions':
            options = reqq['params'][0]
            commands.save_options(UID, options)
            resps.append(response)
        
        elif reqq.functionName == 'WorldService.performAction':
            actionName = reqq['params'][0]
            m_save = reqq['params'][1]
            params = reqq['params'][2]
            object_id = commands.world_perform_action(UID, actionName, m_save, params)
            # This infroms the client of the new (non-temporary) object ID
            response["id"] = object_id
            response["data"] = {"id": object_id} # onMultiComplete and onComplete treat this differently. This is a temporary workaround
            resps.append(response)

        elif reqq.functionName == 'EquipmentWorldService.onUseEquipment':
            action = reqq['params'][0]
            equipment = reqq['params'][1] # The vehicle itself ({id, key}) - nothing server-side is keyed off it
            plots = reqq['params'][2]
            item_name = reqq['params'][3]
            # The response is an Array (or, for 'combine', one per sub-action) built by commands.py - every
            # element is a mini envelope of its own, see commands.equipment_use.
            response["data"] = commands.equipment_use(UID, action, plots, item_name, response["metadata"])
            resps.append(response)

        elif reqq.functionName == 'EquipmentWorldService.onGiftVehiclePart':
            resps.append(response)
        
        elif reqq.functionName == 'WorldService.loadOwnWorld':
            world_type = reqq['params'][0]
            response["data"] = commands.load_own_world(UID, world_type)
            resps.append(response)

        elif reqq.functionName == 'UserService.getGifts':
            response["data"] = commands.get_gifts(UID)
            resps.append(response)

        elif reqq.functionName == 'WorldService.loadNeighborWorld':
            neighbor_id = reqq['params'][0]
            response["data"] = commands.load_neighbor_world(UID, neighbor_id)
            resps.append(response)

        elif reqq.functionName == 'UserService.updateFeatureFrequencyTimestamp':
            feature = reqq['params'][0]
            commands.update_feature_frequency_timestamp(UID, feature)
            resps.append(response)

        elif reqq.functionName == 'UserService.updateFeatureFrequencyWithBackoff':
            feature = reqq['params'][0]
            backoff_increments = reqq['params'][1]
            commands.update_feature_frequency_with_backoff(UID, feature, backoff_increments)
            resps.append(response)

        elif reqq.functionName == 'UserService.publishUserAction':
            action = reqq['params'][0]
            params = reqq['params'][1]
            commands.publish_user_actions(UID, action, params)
            resps.append(response)

        elif reqq.functionName == 'SlotService.spin':
            response["data"] = commands.slot_spin(UID)
            resps.append(response)

        elif reqq.functionName == 'ScratchCardService.getScratchCardData':
            unlock = reqq['params'][0]
            response["data"] = commands.scratch_card_get_data(UID, unlock)
            resps.append(response)

        elif reqq.functionName == 'ScratchCardService.clearCard':
            # No-op: the win/lose outcome is already resolved (and applied) inside getScratchCardData.
            resps.append(response)

        elif reqq.functionName == 'ScratchCardService.grantReward':
            # No-op: ditto - the reward was already applied inside getScratchCardData.
            resps.append(response)

        elif reqq.functionName == 'PigoService.getGameSettings':
            gameTokenName = reqq['params'][0]
            response["data"] = commands.pigo_get_game_settings(UID, gameTokenName)
            resps.append(response)

        elif reqq.functionName == 'PigoService.buyToken':
            gameTokenName = reqq['params'][0]
            response["data"] = commands.pigo_buy_token(UID, gameTokenName)
            resps.append(response)

        elif reqq.functionName == 'PigoService.buyTokenPackage':
            gameTokenName = reqq['params'][0]
            response["data"] = commands.pigo_buy_token_package(UID, gameTokenName)
            resps.append(response)

        elif reqq.functionName == 'PigoService.grantReward':
            gameTokenName = reqq['params'][0]
            itemName = reqq['params'][1]
            response["data"] = commands.pigo_grant_reward(UID, gameTokenName, itemName)
            resps.append(response)

        elif reqq.functionName == 'FarmService.expandFarm':
            # client ref.: src/Transactions/TExpandFarm.as
            # The response *is* the new world payload: onComplete checks its sizeX/sizeY against the
            # bought item's `squares` and then hands it to Global.world.loadObject().
            item_name = reqq['params'][0]
            currency_unit = reqq['params'][1]
            response["data"] = commands.expand_farm(UID, item_name, currency_unit)
            resps.append(response)

        elif reqq.functionName == 'FarmService.buyFuel':
            params_list = reqq.get('params') or []
            fuel_name = str(params_list[0]) if params_list else ""
            response["data"] = commands.buy_fuel(UID, fuel_name)
            resps.append(response)

        elif reqq.functionName == 'UserService.setSeenExpandFarm':
            amount = reqq['params'][0]
            commands.set_seen_expand_farm(UID, amount)
            resps.append(response)

        elif reqq.functionName in ('ZAPIClientService.grantEmailPermissionWithGift',
                                   'ZAPIClientService.grantEmailPermission'):
            # client ref.: src/Transactions/TGrantEmailPermission.as
            response["data"] = commands.grant_email_permission(UID)
            resps.append(response)

        elif reqq.functionName == 'FarmService.buyConsumablePackage':
            package_name = reqq['params'][0]
            response["data"] = commands.buy_consumable_package(UID, package_name)
            resps.append(response)

        elif reqq.functionName == 'IrrigationService.consumeIrrigationPackages':
            action_type = reqq['params'][0]
            amount = reqq['params'][1]
            response["data"] = commands.consume_water_packages(UID, action_type, amount)
            resps.append(response)

        elif reqq.functionName == 'WatchToEarnRewardGrantService.getUserZid':
            response["data"] = commands.w2e_get_user_zid(UID)
            resps.append(response)

        elif reqq.functionName == 'WatchToEarnRewardGrantService.generateDailyTokens':
            response["data"] = commands.w2e_generate_daily_tokens()
            resps.append(response)

        # client ref.: src/Transactions/Quests/*.as, src/Transactions/TMarkQuestAsViewed.as
        # These carry no data of their own - what the client acts on is the refreshed quest list that every
        # response ships in metadata.QuestComponent (see the end of this loop).

        elif reqq.functionName == 'FarmQuestService.fullQuestRefresh':
            commands.full_quest_refresh(UID)
            resps.append(response)

        elif reqq.functionName == 'FarmQuestService.interactedWithQuest':
            quest_name = reqq['params'][0]
            commands.interacted_with_quest(UID, quest_name)
            resps.append(response)

        elif reqq.functionName == 'FarmQuestService.updateRecentlyCompletedQuests':
            quest_name = reqq['params'][0]
            should_generate_friend_reward = reqq['params'][1]
            response["data"] = commands.update_recently_completed_quests(UID, quest_name, should_generate_friend_reward)
            resps.append(response)

        elif reqq.functionName in ('FarmQuestService.userKillQuest', 'FarmQuestService.userPauseQuest'):
            quest_name = reqq['params'][0]
            commands.retire_quest(UID, quest_name)
            resps.append(response)

        elif reqq.functionName == 'FarmQuestService.markViewDialogTaskDone':
            quest_name = reqq['params'][0]
            commands.mark_view_dialog_task_done(UID, quest_name)
            resps.append(response)

        # client ref.: src/Classes/Quest/FarmTask.as (skip) - a few task actions skip through a TSkipQuestTask
        # subclass of their own, with the same (questName, taskIndex) params and the same price. Their onComplete
        # then changes the world client-side only (TSkipBuildingConstruction finishes the construction site,
        # TSkipExpandStorageBuilding expands the building, TSkipRewardCreditTask adds the credits), with no
        # transaction of its own, so those changes are not in the save and are gone on the next login; the
        # server does not model construction or building expansion yet. TSkipGetBushels only adds bushels when
        # the response carries bushelsAdded, which is left out for the same reason.
        elif reqq.functionName in ('FarmQuestService.skipTask',
                                   'FarmQuestService.skipConstructionBuildingTask',
                                   'FarmQuestService.skipExpandStorageBuildingTask',
                                   'FarmQuestService.skipRewardCreditsTask',
                                   'FarmQuestService.skipGetBushelsTask',
                                   'FarmQuestService.skipCompleteFriendSetTask'):
            quest_name = reqq['params'][0]
            task_index = reqq['params'][1]
            commands.skip_quest_task(UID, quest_name, task_index)
            resps.append(response)

        # client ref.: src/Transactions/Quests/TAskForQuestItem.as, src/Classes/Quest/helperactions/AskForItemByFeedHelperAction.as
        # The quest task "Ask friends" button. The server was supposed to answer with a Facebook feed post
        # (data + ts) for the client to publish, and friends answered it through Facebook, which is gone. A
        # response without data is the case onComplete already treats as "no feed to post" (it only logs a stat).
        # recordQuestItemRequest (TRecordQuestItemRequest.as) follows a published post, so it can never be sent
        # here; it is acknowledged for completeness.
        elif reqq.functionName == 'FarmQuestService.askForQuestItem':
            params_list = reqq.get('params') or []
            item_code = str(params_list[1]) if len(params_list) > 1 and params_list[1] else None
            quest_name = str(params_list[0]) if len(params_list) > 0 and params_list[0] else ""
            social.create_help_request(
                from_uid=UID,
                item_code=item_code,
                message=f"Help needed for quest: {quest_name}" if quest_name else "",
            )
            resps.append(response)

        elif reqq.functionName == 'FarmQuestService.recordQuestItemRequest':
            resps.append(response)

        elif reqq.functionName == 'FarmExpressZMCService.sendGiftsFromFlash':
            params_list = reqq.get('params') or []
            gift_code = str(params_list[0]) if len(params_list) > 0 and params_list[0] else ""
            recipient_ids = params_list[1] if len(params_list) > 1 and isinstance(params_list[1], list) else []
            ok, _msg = social.send_direct_gifts(UID, [str(u) for u in recipient_ids], item_code=gift_code)
            response["data"] = {"success": ok, "giftsSent": len(recipient_ids) if ok else 0}
            resps.append(response)

        elif reqq.functionName == 'FarmQuestService.incrementGenericFarmTask':
            task_action = reqq['params'][0]
            commands.increment_generic_farm_task(UID, task_action)
            resps.append(response)

        # client ref.: src/Transactions/TGenericTransaction.as - the Quest Manager window's Start/End
        # buttons, which send through TGenericTransaction rather than a T*.as of their own.

        elif reqq.functionName == 'FarmQuestService.questManagerStartReplayableQuestChain':
            first_quest_name = reqq['params'][0]
            commands.start_replayable_quest_chain(UID, first_quest_name)
            resps.append(response)

        # client ref.: src/Classes/Quest/FarmQuest.as (skipQuest) - the "complete now" button, also through
        # TGenericTransaction with no callback.
        elif reqq.functionName == 'FarmQuestService.skipEntireQuest':
            quest_name = reqq['params'][0]
            commands.skip_entire_quest(UID, quest_name)
            resps.append(response)

        elif reqq.functionName == 'FarmQuestService.questManagerEndReplayableQuestChain':
            quest_name = reqq['params'][0]
            commands.end_replayable_quest_chain(UID, quest_name)
            resps.append(response)

        # client ref.: src/Managers/PostInitSettings.as - the expired events' end-of-event calls, see
        # commands.feature_end_call. Only these methods: an event's other calls (sinkGold, redeemTask...)
        # are bespoke per event and stay in unhandled.log. The calls seen so far:
        #   AmsterdamInnovationService.grantBonus
        #   AnimalSanctuaryV2Service.startQuest
        #   BoatRushService.startQuest, BoatRushService.featureEnd
        #   BoraBoraInnovationService.startQuest
        #   CanadaInnovationService.startQuest
        #   CocowonderlandInnovationService.startQuest
        #   Dec19InnovationService.grantBonus
        #   FarmersMarketInnovationService.startQuest, FarmersMarketInnovationService.onRedeemStarted
        #   Halloween2019InnovationService.startQuest
        #   IrelandInnovationService.startQuest, IrelandInnovationService.fetchDailyLimit,
        #   IrelandInnovationService.getLeaderboardEntries, IrelandInnovationService.onRedeemStarted
        #   IsraelInnovationService.grantBonus
        #   RussiaInnovationService.grantBonus
        #   SouthindiaInnovationService.grantBonus
        #   TropicalMarketInnovationService.startQuest, TropicalMarketInnovationService.featureEnd,
        #   TropicalMarketInnovationService.onRedeemStarted, TropicalMarketInnovationService.updateEscapeTokensCount,
        #   TropicalMarketInnovationService.initializeTropicEscapeConnection
        #   WinterRacingFeatureService.startQuest, WinterRacingFeatureService.featureEnd
        #   WreathFestivalInnovationService.grantBonus
        elif commands.is_feature_end_call(reqq.functionName):
            method = reqq.functionName.split('.')[1]
            feature_name = reqq['params'][0]
            commands.feature_end_call(UID, method, feature_name)
            resps.append(response)

        # client ref.: src/Transactions/TExpansionWorldAccess.as (onComplete)
        # Fired on login once the player reaches expansion-unlock levels with fv_unlock_worlds=1.
        # TExpansionWorldAccess.onComplete checks `if (result)` and casts `result as Array`; returning
        # None (`null` in AS3) triggers `ErrorManager.addError("Invalid result from service method")`,
        # which puts the Flash client out-of-sync and halts TransactionManager from sending any future saves!
        elif _is_world_unlock_call(reqq.functionName):
            response["data"] = []
            resps.append(response)

        elif reqq.functionName == "GrowableContestService.updateAllInviteStates":
            response["data"] = []
            resps.append(response)

        else:
            log_unhandled_command(reqq.functionName, reqq['params'])
            resps.append(response)

        # The response object is the one already in resps, so this reaches the client. It runs here rather
        # than where the dict is built so that the quest list reflects whatever the command just did.
        response["metadata"]["QuestComponent"] = commands.quest_component(UID, reqq.functionName)

    assert len(resps) == len(reqs)

    if needs_save:
        save_session(UID)

    emsg = {
        "serverTime": timestamp_now(),
        "errorType": 0,
        "data": resps
    }

    req = remoting.Response(emsg)
    ev = remoting.Envelope(pyamf.AMF0)
    ev[resp_msg.bodies[0][0]] = req
    # print("[+] Response:", ev)

    ret_body = remoting.encode(ev, strict=True, logger=False).getvalue()
    return Response(ret_body, mimetype='application/x-amf')

@app.route("/sn_app_url/gifts.php", methods=['GET'])
def sn_app_url_gifts():
    template = request.args.get("template")
    ref = request.args.get("ref")
    return redirect("/")

print (" [+] Running server...")

if __name__ == '__main__':
    app.secret_key = auth.get_or_create_secret_key()
    app.root_path = BASE_DIR
    app.template_folder = TEMPLATES_DIR
    app.static_folder = TEMPLATES_DIR
    try:
        from waitress import serve
        print(f" * Serving with Waitress WSGI on http://{BIND_HOST}:{BIND_PORT} (32 threads, keep-alive enabled)")
        serve(app, host=BIND_HOST, port=BIND_PORT, threads=32, connection_limit=512, channel_timeout=60)
    except ImportError:
        app.run(host=BIND_HOST, port=BIND_PORT, debug=False, threaded=True)
    finally:
        for uid in list(all_saves_uids()):
            try:
                save_session(uid)
            except Exception as exc:
                print(f"[!] Failed to flush save for {uid} on shutdown: {exc}")

import base64
import io
import json
import os
import threading
import time
import urllib.error
import urllib.request

from bundle import BASE_DIR

FIREBASE_PROJECT_ID = os.environ.get("FIREBASE_PROJECT_ID", "fbclassic2009").strip() or "fbclassic2009"
AVATARS_DIR = os.path.join(BASE_DIR, "avatars")
_MAX_AVATAR_BYTES = 256 * 1024
_avatar_lock = threading.Lock()
_avatar_cache: dict[str, tuple[bytes, str, int]] = {}


def _firestore_doc_url(uid: str) -> str:
    return (
        f"https://firestore.googleapis.com/v1/projects/{FIREBASE_PROJECT_ID}"
        f"/databases/(default)/documents/avatars/{uid}"
    )


def _normalize_image(raw_bytes: bytes, content_type: str) -> tuple[bytes, str]:
    try:
        from PIL import Image
        im = Image.open(io.BytesIO(raw_bytes))
        im = im.convert("RGBA")
        im.thumbnail((128, 128))
        out = io.BytesIO()
        im.save(out, format="PNG", optimize=True)
        return out.getvalue(), "image/png"
    except ImportError:
        pass
    except Exception as exc:
        raise ValueError(f"Invalid image file: {exc}")

    if len(raw_bytes) > _MAX_AVATAR_BYTES:
        raise ValueError("Avatar image must be 256 KB or smaller.")
    ct = (content_type or "image/png").split(";")[0].strip().lower()
    if ct not in ("image/png", "image/jpeg", "image/jpg", "image/gif", "image/webp"):
        ct = "image/png"
    return raw_bytes, ct


def _firestore_write_avatar(uid: str, data_url: str, content_type: str, updated_at: int) -> None:
    payload = {
        "fields": {
            "uid": {"stringValue": uid},
            "avatarData": {"stringValue": data_url},
            "contentType": {"stringValue": content_type},
            "updatedAt": {"integerValue": str(updated_at)},
        }
    }
    req = urllib.request.Request(
        _firestore_doc_url(uid),
        data=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json"},
        method="PATCH",
    )
    with urllib.request.urlopen(req, timeout=5) as resp:
        resp.read()


def _firestore_read_avatar(uid: str) -> tuple[bytes, str, int] | None:
    req = urllib.request.Request(_firestore_doc_url(uid), method="GET")
    with urllib.request.urlopen(req, timeout=4) as resp:
        doc = json.loads(resp.read().decode("utf-8"))
    fields = doc.get("fields") or {}
    data_url = (fields.get("avatarData") or {}).get("stringValue") or ""
    if not data_url:
        return None
    ct = (fields.get("contentType") or {}).get("stringValue") or "image/png"
    updated_at = int((fields.get("updatedAt") or {}).get("integerValue") or 0)
    if "," in data_url and data_url.startswith("data:"):
        header, b64 = data_url.split(",", 1)
        if ";" in header and ":" in header:
            ct = header[5:].split(";", 1)[0] or ct
        raw = base64.b64decode(b64)
    else:
        raw = base64.b64decode(data_url)
    return raw, ct, updated_at


def _local_avatar_paths(uid: str) -> list[tuple[str, str]]:
    return [
        (os.path.join(AVATARS_DIR, f"{uid}.png"), "image/png"),
        (os.path.join(AVATARS_DIR, f"{uid}.jpg"), "image/jpeg"),
    ]


def save_avatar(uid: str, raw_bytes: bytes, content_type: str = "image/png") -> tuple[bool, str, int]:
    """Validate, persist to Firestore (and local cache), and return (ok, message, version_ts)."""
    if not raw_bytes:
        return False, "No image data provided.", 0
    try:
        clean_bytes, clean_ct = _normalize_image(raw_bytes, content_type)
    except ValueError as exc:
        return False, str(exc), 0

    now = int(time.time())
    b64 = base64.b64encode(clean_bytes).decode("ascii")
    data_url = f"data:{clean_ct};base64,{b64}"

    # Local cache for fast serving & offline resilience
    os.makedirs(AVATARS_DIR, exist_ok=True)
    ext = ".jpg" if clean_ct == "image/jpeg" else ".png"
    local_path = os.path.join(AVATARS_DIR, f"{uid}{ext}")
    tmp_path = local_path + ".tmp"
    with open(tmp_path, "wb") as f:
        f.write(clean_bytes)
    os.replace(tmp_path, local_path)

    with _avatar_lock:
        _avatar_cache[uid] = (clean_bytes, clean_ct, now)

    try:
        _firestore_write_avatar(uid, data_url, clean_ct, now)
        return True, "Avatar saved to Firestore!", now
    except urllib.error.HTTPError as exc:
        print(f"[!] Firestore avatar write HTTP {exc.code} for {uid}: {exc.reason}")
        return True, "Avatar saved locally (enable Firestore on fbclassic2009 to sync).", now
    except Exception as exc:
        print(f"[!] Firestore avatar write failed for {uid}: {exc}")
        return True, "Avatar saved locally (Firestore unreachable).", now


def get_avatar_bytes(uid: str) -> tuple[bytes, str] | None:
    """Load avatar bytes from memory cache, Firestore, or local cache."""
    with _avatar_lock:
        cached = _avatar_cache.get(uid)
        if cached is not None:
            return cached[0], cached[1]

    try:
        fs_res = _firestore_read_avatar(uid)
        if fs_res is not None:
            raw, ct, ver = fs_res
            with _avatar_lock:
                _avatar_cache[uid] = (raw, ct, ver)
            return raw, ct
    except Exception:
        pass

    for path, ct in _local_avatar_paths(uid):
        if os.path.isfile(path):
            try:
                raw = open(path, "rb").read()
                with _avatar_lock:
                    _avatar_cache[uid] = (raw, ct, int(os.path.getmtime(path)))
                return raw, ct
            except Exception:
                pass
    return None

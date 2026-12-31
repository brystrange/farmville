import json
import os
import secrets
import threading
import time

from bundle import BASE_DIR
from game_settings import xp_to_level
from items import get_item_by_code, get_item_by_name, get_items
from player import all_saves_uids, save_session, session as get_save_session
import storage

REQUESTS_FILE = os.path.join(BASE_DIR, "requests.json")
_social_lock = threading.Lock()
_catalog_cache: list[dict] | None = None

_PINNED_PARTS = [
    ("brick", "Brick"),
    ("nail", "Nail"),
    ("woodenboard", "Wooden Board"),
    ("vehiclepart", "Vehicle Part"),
    ("harness", "Harness"),
    ("horseshoe", "Horseshoe"),
    ("bottle", "Baby Bottle"),
    ("wateringcan", "Watering Can"),
    ("rope", "Rope"),
    ("hammer", "Hammer"),
    ("fuel1", "Fuel Can"),
    ("cow", "Cow"),
    ("horse", "Horse"),
    ("chicken", "Chicken"),
    ("sheep", "Sheep"),
    ("pig", "Pig"),
    ("goat", "Goat"),
]


def _load_requests() -> list[dict]:
    if not os.path.exists(REQUESTS_FILE):
        return []
    try:
        with open(REQUESTS_FILE, "r", encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, list) else []
    except Exception:
        return []


def _save_requests(reqs: list[dict]) -> None:
    tmp = REQUESTS_FILE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(reqs, f, indent=2)
    os.replace(tmp, path_or_self := REQUESTS_FILE)


def get_giftable_catalog() -> list[dict]:
    """Return pinned building parts/animals plus all building-part items from items_opt."""
    global _catalog_cache
    if _catalog_cache is not None:
        return _catalog_cache

    seen_names: set[str] = set()
    catalog: list[dict] = []

    for item_name, label in _PINNED_PARTS:
        item = get_item_by_name(item_name)
        if item and item.get("code"):
            seen_names.add(item_name)
            catalog.append({
                "name": item_name,
                "code": item["code"],
                "label": label,
                "category": "Popular",
            })

    for item in get_items():
        name = item.get("name")
        code = item.get("code")
        if not name or not code or name in seen_names:
            continue
        itype = (item.get("type") or "").lower()
        subtype = (item.get("subtype") or "").lower()
        if "buildingpart" in itype or "buildingpart" in subtype or subtype == "parts":
            seen_names.add(name)
            label = item.get("realName") or item.get("name")
            catalog.append({
                "name": name,
                "code": code,
                "label": str(label),
                "category": "Building Parts",
            })

    _catalog_cache = catalog
    return _catalog_cache


def resolve_item(item_name: str | None = None, item_code: str | None = None) -> dict | None:
    if item_name:
        item = get_item_by_name(item_name.strip())
        if item:
            return item
    if item_code:
        item = get_item_by_code(item_code.strip())
        if item:
            return item
    return None


def get_neighbors_for_user(uid: str) -> list[dict]:
    """Return all real player saves (excluding uid) for gifting & requests."""
    neighbors = []
    for other_uid in all_saves_uids():
        if other_uid == uid:
            continue
        save = get_save_session(other_uid)
        if not save:
            continue
        player = save.get("userInfo", {}).get("player", {})
        xp = int(player.get("xp") or 0)
        name = save.get("userInfo", {}).get("attr", {}).get("name") or "Farmer"
        neighbors.append({
            "uid": other_uid,
            "name": name,
            "level": xp_to_level(xp) or 1,
        })
    neighbors.sort(key=lambda n: n["name"].lower())
    return neighbors


def create_help_request(
    from_uid: str,
    item_name: str | None = None,
    item_code: str | None = None,
    to_uids: list[str] | None = None,
    message: str = "",
) -> tuple[bool, dict | str]:
    """Create a multiplayer help request from a player (for building parts or quests)."""
    save = get_save_session(from_uid)
    if save is None:
        return False, "Player save not found."

    item = resolve_item(item_name=item_name, item_code=item_code)
    if item is None:
        item = get_item_by_name("woodenboard") or get_item_by_name("brick")
    if item is None:
        return False, "Requested item not found."

    from_name = save.get("userInfo", {}).get("attr", {}).get("name") or "Farmer"
    clean_targets = [str(u).strip() for u in (to_uids or []) if str(u).strip() and str(u).strip() != from_uid]
    clean_msg = (message or "").strip()[:200] or f"{from_name} needs 1x {item.get('realName') or item['name']}!"

    entry = {
        "id": secrets.token_hex(6),
        "from_uid": from_uid,
        "from_name": from_name,
        "to_uids": clean_targets,  # empty = broadcast to all neighbors
        "item_name": item["name"],
        "item_code": item["code"],
        "item_label": item.get("realName") or item["name"],
        "message": clean_msg,
        "created_at": int(time.time()),
        "fulfilled_by": [],
        "dismissed_by": [],
    }

    with _social_lock:
        reqs = _load_requests()
        reqs.insert(0, entry)
        reqs = reqs[:200]
        _save_requests(reqs)

    return True, entry


def list_requests_for_user(uid: str) -> dict:
    """Return incoming actionable requests and the user's own outgoing requests."""
    with _social_lock:
        reqs = _load_requests()

    incoming = []
    outgoing = []
    for req in reqs:
        if req.get("from_uid") == uid:
            outgoing.append(req)
            continue
        targets = req.get("to_uids") or []
        if targets and uid not in targets:
            continue
        if uid in (req.get("fulfilled_by") or []) or uid in (req.get("dismissed_by") or []):
            continue
        incoming.append(req)

    return {
        "incoming": incoming[:50],
        "outgoing": outgoing[:20],
        "unread_count": len(incoming),
    }


def fulfill_help_request(helper_uid: str, request_id: str) -> tuple[bool, str]:
    """Send the requested part to the requester's Gift Box and mark fulfilled for helper_uid."""
    helper_save = get_save_session(helper_uid)
    if helper_save is None:
        return False, "Helper save not found."

    with _social_lock:
        reqs = _load_requests()
        target_req = next((r for r in reqs if r.get("id") == request_id), None)
        if target_req is None:
            return False, "Request not found."
        if target_req.get("from_uid") == helper_uid:
            return False, "You cannot fulfill your own request."
        if helper_uid in (target_req.get("fulfilled_by") or []):
            return False, "You already helped with this request."

        from_uid = target_req["from_uid"]
        target_save = get_save_session(from_uid)
        if target_save is None:
            return False, "Requester farm save not found."

        item_name = target_req["item_name"]
        if not get_item_by_name(item_name):
            return False, f"Unknown item '{item_name}'."

        storage.store_deposit_item_by_name(
            target_save,
            item_name,
            1,
            group=storage.GIFTBOX_ID,
            sender=helper_uid,
        )
        save_session(from_uid)

        target_req.setdefault("fulfilled_by", []).append(helper_uid)
        _save_requests(reqs)

    return True, f"Sent 1x {target_req.get('item_label', item_name)} to {target_req.get('from_name', 'Neighbor')}'s Gift Box!"


def dismiss_help_request(uid: str, request_id: str) -> tuple[bool, str]:
    """Hide a request from uid's mailbox (or delete if uid is the requester)."""
    with _social_lock:
        reqs = _load_requests()
        for i, req in enumerate(reqs):
            if req.get("id") == request_id:
                if req.get("from_uid") == uid:
                    del reqs[i]
                else:
                    dismissed = req.setdefault("dismissed_by", [])
                    if uid not in dismissed:
                        dismissed.append(uid)
                _save_requests(reqs)
                return True, "Request removed."
    return False, "Request not found."


def send_direct_gift(
    sender_uid: str,
    to_uid: str,
    item_name: str | None = None,
    item_code: str | None = None,
) -> tuple[bool, str]:
    """Send 1x of an item directly into a neighbor's Gift Box."""
    if sender_uid == to_uid:
        return False, "You cannot send a gift to yourself."
    if get_save_session(sender_uid) is None:
        return False, "Sender save not found."
    target_save = get_save_session(to_uid)
    if target_save is None:
        return False, "Recipient farm save not found."

    item = resolve_item(item_name=item_name, item_code=item_code)
    if item is None:
        return False, "Gift item not found."

    storage.store_deposit_item_by_name(
        target_save,
        item["name"],
        1,
        group=storage.GIFTBOX_ID,
        sender=sender_uid,
    )
    save_session(to_uid)
    to_name = target_save.get("userInfo", {}).get("attr", {}).get("name") or "Neighbor"
    label = item.get("realName") or item["name"]
    return True, f"Sent 1x {label} to {to_name}'s Gift Box!"

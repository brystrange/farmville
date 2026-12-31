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
FRIENDS_FILE = os.path.join(BASE_DIR, "friends.json")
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
    os.replace(tmp, REQUESTS_FILE)


def _load_friends_data() -> dict:
    if not os.path.exists(FRIENDS_FILE):
        return {"friends": {}, "friend_requests": [], "gift_log": {}}
    try:
        with open(FRIENDS_FILE, "r", encoding="utf-8") as f:
            data = json.load(f)
        if not isinstance(data, dict):
            return {"friends": {}, "friend_requests": [], "gift_log": {}}
        data.setdefault("friends", {})
        data.setdefault("friend_requests", [])
        data.setdefault("gift_log", {})
        return data
    except Exception:
        return {"friends": {}, "friend_requests": [], "gift_log": {}}


def _today_str() -> str:
    return time.strftime("%Y-%m-%d")


def _get_item_icon_url(item: dict | None) -> str:
    if not isinstance(item, dict):
        return ""
    imgs = item.get("image")
    if not isinstance(imgs, list):
        return ""
    for preferred in ("icon", "feed"):
        for im in imgs:
            if isinstance(im, dict) and im.get("name") == preferred and im.get("url"):
                return "/" + str(im["url"]).lstrip("/")
    return ""


def _save_friends_data(data: dict) -> None:
    tmp = FRIENDS_FILE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=2)
    os.replace(tmp, FRIENDS_FILE)


def get_friend_uids(uid: str) -> list[str]:
    """Return explicit added friend UIDs for uid (empty by default)."""
    with _social_lock:
        data = _load_friends_data()
        raw = data["friends"].get(uid, [])
        return [str(u) for u in raw if str(u) != uid]


def send_friend_request(from_uid: str, to_uid: str) -> tuple[bool, str]:
    if not to_uid or from_uid == to_uid:
        return False, "Invalid player selected."
    from_save = get_save_session(from_uid)
    to_save = get_save_session(to_uid)
    if not from_save or not to_save:
        return False, "Player save not found."
    from_name = from_save.get("userInfo", {}).get("attr", {}).get("name") or "Farmer"
    to_name = to_save.get("userInfo", {}).get("attr", {}).get("name") or "Farmer"

    with _social_lock:
        data = _load_friends_data()
        if to_uid in data["friends"].get(from_uid, []):
            return False, f"You and {to_name} are already friends."
        # If the other user already sent us a request, auto-accept both ways!
        for i, fr in enumerate(data["friend_requests"]):
            if fr.get("from_uid") == to_uid and fr.get("to_uid") == from_uid:
                data["friends"].setdefault(from_uid, [])
                data["friends"].setdefault(to_uid, [])
                if to_uid not in data["friends"][from_uid]:
                    data["friends"][from_uid].append(to_uid)
                if from_uid not in data["friends"][to_uid]:
                    data["friends"][to_uid].append(from_uid)
                del data["friend_requests"][i]
                _save_friends_data(data)
                return True, f"Accepted {to_name}'s friend request! Reload Game to update your Neighbor Bar."
            if fr.get("from_uid") == from_uid and fr.get("to_uid") == to_uid:
                return False, f"Friend request already sent to {to_name}."

        data["friend_requests"].insert(0, {
            "id": secrets.token_hex(6),
            "from_uid": from_uid,
            "from_name": from_name,
            "to_uid": to_uid,
            "to_name": to_name,
            "created_at": int(time.time()),
        })
        _save_friends_data(data)
    return True, f"Friend request sent to {to_name}!"


def respond_friend_request(uid: str, request_id: str, accept: bool) -> tuple[bool, str]:
    with _social_lock:
        data = _load_friends_data()
        for i, fr in enumerate(data["friend_requests"]):
            if fr.get("id") == request_id and fr.get("to_uid") == uid:
                from_uid = fr["from_uid"]
                from_name = fr.get("from_name") or "Farmer"
                del data["friend_requests"][i]
                if accept:
                    data["friends"].setdefault(uid, [])
                    data["friends"].setdefault(from_uid, [])
                    if from_uid not in data["friends"][uid]:
                        data["friends"][uid].append(from_uid)
                    if uid not in data["friends"][from_uid]:
                        data["friends"][from_uid].append(uid)
                _save_friends_data(data)
                if accept:
                    return True, f"You and {from_name} are now friends! Reload Game to see them in your Neighbor Bar."
                return True, f"Declined friend request from {from_name}."
    return False, "Friend request not found."


def remove_friend(uid: str, friend_uid: str) -> tuple[bool, str]:
    with _social_lock:
        data = _load_friends_data()
        f1 = data["friends"].get(uid, [])
        f2 = data["friends"].get(friend_uid, [])
        if friend_uid in f1:
            f1.remove(friend_uid)
        if uid in f2:
            f2.remove(uid)
        _save_friends_data(data)
    return True, "Friend removed. Reload Game to update your Neighbor Bar."


def list_friend_data(uid: str) -> dict:
    from player import profile_pic
    with _social_lock:
        data = _load_friends_data()
        friend_set = set(data["friends"].get(uid, []))
        incoming_fr = [
            dict(fr, from_avatar=profile_pic(str(fr.get("from_uid") or "")))
            for fr in data["friend_requests"]
            if fr.get("to_uid") == uid
        ]
        sent_to = {fr.get("to_uid") for fr in data["friend_requests"] if fr.get("from_uid") == uid}

    friends = []
    discover = []
    for other_uid in all_saves_uids():
        if other_uid == uid:
            continue
        save = get_save_session(other_uid)
        if not save:
            continue
        xp = int(save.get("userInfo", {}).get("player", {}).get("xp") or 0)
        name = save.get("userInfo", {}).get("attr", {}).get("name") or "Farmer"
        entry = {
            "uid": other_uid,
            "name": name,
            "level": xp_to_level(xp) or 1,
            "avatar": profile_pic(other_uid),
        }
        if other_uid in friend_set:
            friends.append(entry)
        else:
            entry["pending_sent"] = other_uid in sent_to
            discover.append(entry)

    friends.sort(key=lambda x: x["name"].lower())
    discover.sort(key=lambda x: x["name"].lower())
    return {
        "friends": friends,
        "incoming_friend_requests": incoming_fr,
        "discover_players": discover,
    }


def _short_flash_name(raw_name: str | None) -> str:
    s = str(raw_name or "Farmer").strip() or "Farmer"
    return s if len(s) <= 10 else (s[:8] + "..")


def get_r2_flash_neighbors(uid: str) -> dict:
    """Populate FriendListService.getFriendsForR2FlashNeighborFlow for the in-game Add Neighbors dialog."""
    from player import profile_pic
    fdata = list_friend_data(uid)

    def _fmt(entry: dict) -> dict:
        other_uid = entry["uid"]
        name = _short_flash_name(entry.get("name"))
        pic = profile_pic(other_uid)
        return {
            "uid": other_uid,
            "zid": other_uid,
            "name": name,
            "first_name": name,
            "last_name": "",
            "pic_square": pic,
            "pic_big": pic,
            "level": entry.get("level", 1),
            "is_app_user": True,
            "valid": True,
        }

    non_friends = [_fmt(p) for p in fdata["discover_players"] if not p.get("pending_sent")]
    current_friends = [_fmt(f) for f in fdata["friends"]]
    return {
        "requestedFriends": {
            "GhostNeighbor": [],
            "FarmVille": non_friends,
            "Facebook": non_friends,
            "PossibleCommunity": non_friends,
            "CurrentAllNeighbor": current_friends,
        }
    }


def get_flash_gift_name_list() -> list[str]:
    """Return item names for GiftingService.getGiftNameList (FreeGiftSelectionWindow)."""
    names = []
    seen = set()
    for c in get_giftable_catalog():
        n = c["name"]
        if n not in seen:
            seen.add(n)
            names.append(n)
    for item in get_items():
        n = item.get("name")
        if not n or n in seen:
            continue
        if str(item.get("giftable", "")).lower() == "true":
            seen.add(n)
            names.append(n)
    return names


def get_r2_free_gift_friends(uid: str) -> dict:
    """Populate FriendListService.getFriendsForR2FreeGifts (only friends not yet gifted today)."""
    from player import profile_pic
    eligible = []
    for nb in get_neighbors_for_user(uid):
        if nb.get("gifted_today"):
            continue
        other_uid = nb["uid"]
        name = _short_flash_name(nb.get("name"))
        pic = profile_pic(other_uid)
        eligible.append({
            "uid": other_uid,
            "zid": other_uid,
            "name": name,
            "first_name": name,
            "last_name": "",
            "pic_square": pic,
            "pic_big": pic,
            "level": nb.get("level", 1),
            "is_app_user": True,
            "valid": True,
        })
    return {
        "requestedFriends": {
            "GhostNeighbor": [],
            "FarmVille": eligible,
            "Facebook": eligible,
            "PossibleCommunity": [],
            "CurrentAllNeighbor": eligible,
        }
    }


def get_r2_ask_friends(uid: str) -> list[dict]:
    """Return all added friends formatted for UserService.getAskItemFriends (MFSAskMats)."""
    from player import profile_pic
    friends = []
    for nb in get_neighbors_for_user(uid):
        other_uid = nb["uid"]
        name = _short_flash_name(nb.get("name"))
        pic = profile_pic(other_uid)
        friends.append({
            "uid": other_uid,
            "zid": other_uid,
            "name": name,
            "first_name": name,
            "last_name": "",
            "pic_square": pic,
            "pic_big": pic,
            "level": nb.get("level", 1),
            "is_app_user": True,
            "valid": True,
        })
    return friends


def get_ineligible_gift_recipients(uid: str) -> list[str]:
    """Return friend UIDs that already received a gift today."""
    return [nb["uid"] for nb in get_neighbors_for_user(uid) if nb.get("gifted_today")]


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
                "icon": _get_item_icon_url(item),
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
                "icon": _get_item_icon_url(item),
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
    """Return added friends (excluding uid) for gifting & requests, with daily gift status."""
    from player import profile_pic
    today = _today_str()
    with _social_lock:
        data = _load_friends_data()
        friend_set = {str(u) for u in data["friends"].get(uid, []) if str(u) != uid}
        gifted_map = data.get("gift_log", {}).get(uid, {})

    neighbors = []
    for other_uid in all_saves_uids():
        if other_uid == uid or other_uid not in friend_set:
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
            "avatar": profile_pic(other_uid),
            "gifted_today": gifted_map.get(other_uid) == today,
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
        "item_icon": _get_item_icon_url(item),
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
    """Return incoming actionable requests (from added friends) and the user's own outgoing requests."""
    friend_set = set(get_friend_uids(uid))
    with _social_lock:
        reqs = _load_requests()

    incoming = []
    outgoing = []
    for req in reqs:
        if not req.get("item_icon") and req.get("item_name"):
            req = dict(req)
            req["item_icon"] = _get_item_icon_url(get_item_by_name(req["item_name"]))
        if not req.get("from_avatar") and req.get("from_uid"):
            from player import profile_pic
            req = dict(req)
            req["from_avatar"] = profile_pic(str(req["from_uid"]))
        if req.get("from_uid") == uid:
            outgoing.append(req)
            continue
        if req.get("from_uid") not in friend_set:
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
    """Send 1x of an item directly into a neighbor's Gift Box (max 1 per day per friend)."""
    ok, msg = send_direct_gifts(sender_uid, [to_uid], item_name=item_name, item_code=item_code)
    return ok, msg


def send_direct_gifts(
    sender_uid: str,
    to_uids: list[str],
    item_name: str | None = None,
    item_code: str | None = None,
) -> tuple[bool, str]:
    """Send 1x of an item to one or more friends, enforcing 1 gift per day per friend."""
    if get_save_session(sender_uid) is None:
        return False, "Sender save not found."
    item = resolve_item(item_name=item_name, item_code=item_code)
    if item is None:
        return False, "Gift item not found."

    clean_targets = []
    seen = set()
    for raw_uid in to_uids or []:
        u = str(raw_uid or "").strip()
        if u and u != sender_uid and u not in seen:
            seen.add(u)
            clean_targets.append(u)
    if not clean_targets:
        return False, "Please select at least one friend."

    today = _today_str()
    sent_names = []
    already_names = []
    missing_count = 0

    with _social_lock:
        data = _load_friends_data()
        sender_log = data.setdefault("gift_log", {}).setdefault(sender_uid, {})
        for to_uid in clean_targets:
            target_save = get_save_session(to_uid)
            if target_save is None:
                missing_count += 1
                continue
            to_name = target_save.get("userInfo", {}).get("attr", {}).get("name") or "Neighbor"
            if sender_log.get(to_uid) == today:
                already_names.append(to_name)
                continue
            storage.store_deposit_item_by_name(
                target_save,
                item["name"],
                1,
                group=storage.GIFTBOX_ID,
                sender=sender_uid,
            )
            save_session(to_uid)
            sender_log[to_uid] = today
            sent_names.append(to_name)
        if sent_names:
            _save_friends_data(data)

    label = item.get("realName") or item["name"]
    if not sent_names:
        if already_names:
            return False, f"Already sent a gift today to {', '.join(already_names)} (limit: 1 gift per friend per day)."
        return False, "No valid friends selected."

    msg = f"Sent 1x {label} to {', '.join(sent_names)}!"
    if already_names:
        msg += f" Skipped {', '.join(already_names)} (already gifted today)."
    return True, msg

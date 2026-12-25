from datetime import UTC, datetime, timedelta
from hashlib import sha256
from secrets import token_hex

from pymongo.errors import DuplicateKeyError

from app.lib.log import get_logger

from .connection import db, users_collection
from .users import observed_user_fields

logger = get_logger("auth")
KITSU_CATALOGS = {
    "kitsu_current": "Watching",
    "kitsu_planned": "Plan to Watch",
    "kitsu_completed": "Completed",
    "kitsu_on_hold": "On Hold",
    "kitsu_dropped": "Dropped",
    "kitsu_favourites": "Favourites",
}
_KITSU_DEFAULT_CATALOGS = tuple(catalog for catalog in KITSU_CATALOGS if catalog != "kitsu_favourites")
KITSU_PROFILE_FIELDS = ("kitsu_user_id", "kitsu_username", "kitsu_avatar", "kitsu_link_id")
KITSU_USER_FIELDS = (*KITSU_PROFILE_FIELDS, "kitsu_enabled", "kitsu_sync_progress")


def grants():
    return db.get_collection("kitsu_user_grants")


def claim_kitsu_lease(key: str) -> str | None:
    owner = token_hex(16)
    now = datetime.now(UTC).replace(tzinfo=None)
    try:
        db.get_collection("kitsu_user_leases").update_one(
            {"_id": key, "expires_at": {"$lte": now}},
            {"$set": {"owner": owner, "expires_at": now + timedelta(seconds=30)}},
            upsert=True,
        )
    except DuplicateKeyError:
        return None
    return owner


def owns_kitsu_lease(key: str, owner: str) -> bool:
    return (
        db.get_collection("kitsu_user_leases").find_one(
            {"_id": key, "owner": owner, "expires_at": {"$gt": datetime.now(UTC).replace(tzinfo=None)}},
            {"_id": 1},
        )
        is not None
    )


def release_kitsu_lease(key: str, owner: str) -> None:
    try:
        db.get_collection("kitsu_user_leases").delete_one({"_id": key, "owner": owner})
    except Exception as error:
        logger.warning("Could not release Kitsu lease: %s", type(error).__name__)


def get_kitsu_grant(user: dict, projection: dict | None = None) -> dict | None:
    if not user.get("uid") or not user.get("kitsu_link_id") or not user.get("kitsu_user_id"):
        return None
    if projection and "token_expired" in projection:
        # A login that can't be read counts as expired, and that only shows when the tokens are read too.
        projection = {**projection, "access_token": 1, "refresh_token": 1}
    try:
        return grants().find_one({"_id": str(user["uid"]), "link_id": user["kitsu_link_id"]}, projection)
    except Exception as error:
        logger.warning("Could not read Kitsu grant: %s", type(error).__name__)
        return None


def grant_selector(grant: dict) -> dict:
    return {key: grant[key] for key in ("_id", "link_id", "revision")}


def token_fields(fields: dict) -> dict:
    return {
        **fields,
        "refresh_token_sha256": sha256(fields["refresh_token"].encode()).hexdigest(),
        "revision": token_hex(16),
    }


def link_kitsu(user: dict, profile: dict, fields: dict, previous: dict | None) -> bool:
    lease_key = f"link:{user['uid']}"
    owner = claim_kitsu_lease(lease_key)
    if owner is None:
        return False
    try:
        return _link_kitsu(user, profile, fields, previous)
    finally:
        release_kitsu_lease(lease_key, owner)


def _link_kitsu(user: dict, profile: dict, fields: dict, previous: dict | None) -> bool:
    uid = str(user["uid"])
    user_filter = {"uid": uid, "kitsu_link_id": user.get("kitsu_link_id")}
    if not users_collection.find_one(user_filter, {"_id": 1}):
        return False

    link_id = token_hex(16)
    grant = {"_id": uid, "link_id": link_id, **token_fields(fields)}
    collection = grants()
    if previous is None:
        stored = collection.find_one({"_id": uid})
        if stored:
            # Recover a grant left behind by a worker that stopped between the two writes.
            if stored["link_id"] == user.get("kitsu_link_id"):
                return False
            if not collection.replace_one(grant_selector(stored), grant).matched_count:
                return False
        else:
            try:
                collection.insert_one(grant)
            except DuplicateKeyError:
                return False
    elif not collection.replace_one(grant_selector(previous), grant).matched_count:
        return False

    profile_fields = {
        "kitsu_user_id": profile["id"],
        "kitsu_username": profile["username"],
        "kitsu_avatar": profile["avatar"],
        "kitsu_link_id": link_id,
        "kitsu_enabled": True,
        "kitsu_sync_progress": True,
    }
    if str(user.get("kitsu_user_id") or "") == str(profile["id"]):
        # Renewing the same Kitsu account keeps the user's saved on/off choices.
        for key in ("kitsu_enabled", "kitsu_sync_progress"):
            if key in user:
                profile_fields.pop(key)
    matched = False
    try:
        current = user
        for _ in range(3):
            selector = dict(user_filter)
            fields = dict(profile_fields)
            # Guard first-link defaults against a configure save rebasing the catalog editor.
            order = current.get("catalogs_order") or current.get("catalogs") or []
            if not any(catalog_id in KITSU_CATALOGS for catalog_id in order):
                selector.update(observed_user_fields(current, ("catalogs_order", "catalogs")))
                fields["catalogs_order"] = [*order, *_KITSU_DEFAULT_CATALOGS]
                if current.get("catalogs") is not None:
                    fields["catalogs"] = list(dict.fromkeys([*current["catalogs"], *_KITSU_DEFAULT_CATALOGS]))
            result = users_collection.update_one(
                selector, {"$set": fields, "$unset": {"last_sync.kitsu": ""}}
            )
            if result.matched_count:
                matched = True
                break
            current = users_collection.find_one(user_filter, {"catalogs_order": 1, "catalogs": 1})
            if current is None:
                break
        return matched
    finally:
        # A failed profile update must not leave an inaccessible grant behind. Restore only while
        # the old profile is still current, and only if this operation still owns the grant.
        if not matched:
            current = users_collection.find_one({"uid": uid}, {"kitsu_link_id": 1})
            if current is None or current.get("kitsu_link_id") != link_id:
                owned = {"_id": uid, "link_id": link_id}
                if previous and current and current.get("kitsu_link_id") == previous["link_id"]:
                    collection.replace_one(owned, previous)
                else:
                    collection.delete_one(owned)


def unlink_kitsu(user: dict) -> tuple[bool, dict | None]:
    uid = str(user["uid"])
    link_id = user.get("kitsu_link_id")
    if not link_id:
        return True, None
    lease_key = f"link:{uid}"
    owner = claim_kitsu_lease(lease_key)
    if owner is None:
        return False, None
    try:
        # Return the grant actually deleted, including any refresh that won just before this write.
        removed = grants().find_one_and_delete({"_id": uid, "link_id": link_id})
        result = users_collection.update_one(
            {"uid": uid, "kitsu_link_id": link_id},
            {"$unset": dict.fromkeys((*KITSU_USER_FIELDS, "last_sync.kitsu"), "")},
        )
        return bool(result.matched_count), removed
    finally:
        release_kitsu_lease(lease_key, owner)


def invalidate_kitsu_cache(uid: str, link_id: str, kitsu_id: str | None = None) -> None:
    query = {"uid": uid, "tracker": "kitsu", "kitsu_link_id": link_id}
    try:
        db.get_collection("user_watchlist_cache").delete_many(query)
        if kitsu_id:
            query["kitsu_id"] = str(kitsu_id)
        db.get_collection("user_anime_status_cache").delete_many(query)
        db.get_collection("tracker_compare_cache").delete_many({"uid": uid, "tracker": "kitsu"})
    except Exception as error:
        logger.warning("Could not invalidate Kitsu cache: %s", type(error).__name__)

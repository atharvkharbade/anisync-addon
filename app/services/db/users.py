import secrets

from pymongo.errors import DuplicateKeyError

from app.lib.log import get_logger

from .connection import users_collection

logger = get_logger("auth")


def get_user_by_manifest_token(token: str) -> dict | None:
    if not token or not isinstance(token, str):
        return None
    user = users_collection.find_one({"manifest_token": token})
    if user:
        user.setdefault("metadata_language", "eng")
    return user


def lookup_user_key(key: str) -> tuple[dict | None, str | None]:
    """Resolve a token, exact UID, or supported legacy UID alias in that order."""
    if not isinstance(key, str) or not key:
        return None, None
    user = get_user_by_manifest_token(key)
    if user:
        return user, "token"

    user = users_collection.find_one({"uid": key})
    if user:
        user.setdefault("metadata_language", "eng")
        return user, "uid"

    for prefix in ("al_", "simkl_"):
        if key.startswith(prefix):
            user = users_collection.find_one({"uid": key.removeprefix(prefix)})
            if user:
                user.setdefault("metadata_language", "eng")
                return user, "prefixed_uid"
            break
    return None, None


def legacy_uid_allowed(user: dict, lookup: str = "uid") -> bool:
    return (
        not user.get("manifest_token")
        or bool(user.get("allow_legacy_uid", False))
        or (lookup == "uid" and bool(user.get("is_guest")))
    )


def get_user(user_id: str, for_manifest: bool = False, *, provision_guest: bool = False) -> dict | None:
    user, lookup = lookup_user_key(user_id)
    if user and for_manifest and lookup != "token" and not legacy_uid_allowed(user, lookup):
        return None
    return user


def find_user_by_mal_id(mal_id: str) -> dict | None:
    return users_collection.find_one({"$or": [{"uid": str(mal_id)}, {"mal_id": str(mal_id)}]})


def find_user_by_anilist_id(anilist_id: str) -> dict | None:
    return users_collection.find_one(
        {"$or": [{"uid": f"al_{anilist_id}"}, {"uid": str(anilist_id)}, {"anilist_id": str(anilist_id)}]}
    )


def find_user_by_simkl_id(simkl_id: str) -> dict | None:
    return users_collection.find_one(
        {"$or": [{"uid": f"simkl_{simkl_id}"}, {"uid": str(simkl_id)}, {"simkl_id": str(simkl_id)}]}
    )


def user_document_selector(user: dict) -> dict:
    selector = {"uid": str(user["uid"])}
    if "_id" in user:
        selector["_id"] = user["_id"]
    return selector


def observed_user_fields(user: dict, fields) -> dict:
    """Build equality predicates that distinguish a missing field from a stored null."""
    return {
        field: {"$exists": False} if field not in user else (
            {"$eq": None, "$exists": True} if user[field] is None else {"$eq": user[field]}
        )
        for field in fields
    }


def update_user_fields(
    uid: str, set_fields: dict | None = None, unset_fields: list[str] | None = None, *, expected: dict | None = None
) -> bool:
    """Atomically update specific fields on a user document using $set and $unset.
    Prevents race conditions where full document replace_one clobbers concurrent updates.
    """
    if not uid:
        return False
    update_doc = {}
    if set_fields:
        update_doc["$set"] = set_fields
    if unset_fields:
        update_doc["$unset"] = dict.fromkeys(unset_fields, "")
    try:
        selector = {"uid": str(uid), **(expected or {})}
        if not update_doc:
            return expected is None or users_collection.find_one(selector, {"_id": 1}) is not None
        res = users_collection.update_one(selector, update_doc)
        return bool(res.acknowledged and (expected is None or res.matched_count))
    except Exception as e:
        logger.error("Failed to update user fields: %s", type(e).__name__)
        return False


def insert_user(user_details: dict) -> bool:
    """Create a user once. A UID collision must never overwrite an existing account."""
    uid = user_details.get("uid") or user_details.get("id")
    if not uid:
        return False
    user_details["uid"] = str(uid)
    if "manifest_token" not in user_details:
        user_details["manifest_token"] = secrets.token_urlsafe(16)
        user_details["allow_legacy_uid"] = False
    if not user_details.get("is_guest"):
        if "tracking_events_enabled" not in user_details:
            user_details["tracking_events_enabled"] = True
        if not user_details.get("tracking_events_revision"):
            user_details["tracking_events_revision"] = secrets.token_hex(12)
    try:
        return users_collection.insert_one(user_details).acknowledged
    except DuplicateKeyError:
        return False


def store_user(user_details: dict) -> bool:
    """Legacy fixture/compatibility writer. Request paths should use scoped field updates."""
    uid = user_details.get("uid") or user_details.get("id")
    if not uid:
        return False
    user_details["uid"] = str(uid)
    existing = users_collection.find_one({"uid": str(uid)})
    if existing:
        if "_id" in existing and "_id" not in user_details:
            user_details["_id"] = existing["_id"]
        if "manifest_token" in existing and "manifest_token" not in user_details:
            user_details["manifest_token"] = existing["manifest_token"]
        if "allow_legacy_uid" in existing and "allow_legacy_uid" not in user_details:
            user_details["allow_legacy_uid"] = existing["allow_legacy_uid"]
        return users_collection.replace_one({"uid": str(uid)}, user_details).acknowledged

    return insert_user(user_details)

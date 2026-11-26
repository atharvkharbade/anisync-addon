import secrets
from datetime import UTC, datetime

from pymongo.errors import DuplicateKeyError

from app.lib.catalog_defaults import DISCOVERY_CATALOG_IDS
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


def get_user(user_id: str, for_manifest: bool = False, *, provision_guest: bool = True) -> dict | None:
    if not user_id:
        return None

    # 1. Try secure manifest_token match first (O(1) index lookup)
    user = users_collection.find_one({"manifest_token": user_id})
    if user:
        user.setdefault("metadata_language", "eng")
        return user

    # 2. Try exact match on uid for legacy users
    user = users_collection.find_one({"uid": user_id})
    if user:
        if for_manifest and user.get("manifest_token") and not user.get("allow_legacy_uid", False) and not user.get("is_guest"):
            return None
        user.setdefault("metadata_language", "eng")
        return user

    # 3. Support stripping prefixes (e.g., al_6613976 -> 6613976)
    if user_id.startswith("al_"):
        stripped = user_id[3:]
        user = users_collection.find_one({"uid": stripped})
        if user:
            if for_manifest and user.get("manifest_token") and not user.get("allow_legacy_uid", False):
                return None
            user.setdefault("metadata_language", "eng")
            return user
    elif user_id.startswith("simkl_"):
        stripped = user_id[6:]
        user = users_collection.find_one({"uid": stripped})
        if user:
            if for_manifest and user.get("manifest_token") and not user.get("allow_legacy_uid", False):
                return None
            user.setdefault("metadata_language", "eng")
            return user

    # 4. Support guest user auto-provisioning
    if provision_guest and user_id.startswith("guest_"):
        guest_user = {
            "uid": user_id,
            "manifest_token": secrets.token_urlsafe(16),
            "allow_legacy_uid": False,
            "username": "Guest User",
            "is_guest": True,
            "enable_discovery_catalogs": True,
            "enable_catalogs": False,
            "enable_recommendations": False,
            "enable_search": True,
            "hide_nsfw": True,
            "title_language": "english",
            "metadata_language": "eng",
            "metadata_provider": "kitsu",
            "meta_synopsis_provider": "kitsu",
            "meta_episodes_provider": "anizp",
            "meta_poster_provider": "anilist",
            "meta_backdrop_provider": "cinemeta",
            "meta_airing_provider": "anilist",
            "catalogs": ["anisync_search", *DISCOVERY_CATALOG_IDS],
            "created_at": datetime.now(UTC).replace(tzinfo=None),
        }
        try:
            users_collection.update_one({"uid": user_id}, {"$setOnInsert": guest_user}, upsert=True)
            return users_collection.find_one({"uid": user_id}) or guest_user
        except Exception as e:
            logger.error("Failed to auto-provision guest: %s", type(e).__name__)
            return guest_user

    return None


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

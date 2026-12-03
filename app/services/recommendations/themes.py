"""Durable theme assignments and the shared visibility rules for their catalog IDs."""

from datetime import UTC, datetime

from app.services.db import db
from app.services.db.playback_grants import account_lock, exact_user, transfer_in_progress

THEME_IDS = ("anisync_theme_1", "anisync_theme_2", "anisync_theme_3")
ADULT_THEME_GENRES = frozenset({"Ecchi", "Hentai"})
THEME_COLLECTION = "recommendation_themes"
theme_collection = db.get_collection(THEME_COLLECTION)


def theme_count(value) -> int:
    if isinstance(value, bool) or not isinstance(value, (str, int)):
        return 0
    try:
        return max(0, min(len(THEME_IDS), int(value)))
    except ValueError:
        return 0


def visible_theme_ids(user: dict) -> tuple[str, ...]:
    if user.get("is_guest") or not user.get("enable_recommendations"):
        return ()
    ids = THEME_IDS[: theme_count(user.get("rec_theme_rows"))]
    catalogs = user.get("catalogs")
    return ids if catalogs is None else tuple(catalog for catalog in ids if catalog in catalogs)


def theme_allowed(row: dict, user: dict) -> bool:
    return not (user.get("hide_nsfw", True) and row.get("genre") in ADULT_THEME_GENRES)


def read_theme_map(uid: str) -> dict:
    doc = theme_collection.find_one({"_id": str(uid)}) if uid else None
    return (doc or {}).get("rows") or {}


def prune_theme_map(uid: str, count: int) -> None:
    """Called while saving a lower count under the account lock."""
    if not count:
        theme_collection.delete_one({"_id": uid})
    else:
        theme_collection.update_one(
            {"_id": uid},
            {"$unset": dict.fromkeys((f"rows.{key}" for key in THEME_IDS[count:]), "")},
        )


def clear_theme_items(uid: str, database) -> None:
    database.get_collection(THEME_COLLECTION).update_one(
        {"_id": uid},
        {"$unset": dict.fromkeys((f"rows.{key}.items" for key in THEME_IDS), "")},
    )


def publish_theme_map(
    uid: str,
    owner: str,
    signature: str,
    previous: dict,
    refreshed: dict,
) -> bool:
    from app.services.recommendations.cache import recommendation_signature, recommendations_cache_collection

    # Deletion, transfer, playback invalidation and count changes also take this lock.
    with account_lock(uid):
        user = exact_user(uid)
        if (
            not user
            or not visible_theme_ids(user)
            or transfer_in_progress(uid)
            or recommendation_signature(user) != signature
            or not recommendations_cache_collection.find_one(
                {"uid": uid, "lease_owner": owner, "lease_until": {"$gt": datetime.now(UTC)}},
                {"_id": 1},
            )
            or read_theme_map(uid) != previous
        ):
            return False
        if refreshed != previous:
            theme_collection.update_one({"_id": uid}, {"$set": {"rows": refreshed}}, upsert=True)
        return True

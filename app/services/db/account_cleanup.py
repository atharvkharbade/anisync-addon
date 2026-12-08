from app.services.db.install_links import install_key_digest, uid_install_keys
from app.services.db.playback_grants import clear_accounts
from app.services.simkl_membership import SIMKL_MEMBERSHIP_COLLECTION

RETIRED_LEGACY_INSTALL_KEYS = "retired_legacy_install_keys"


def retire_prefixed_install_key(database, uid):
    """Prevent a deleted exact UID from falling through to a different legacy account."""
    if uid.startswith(("al_", "simkl_")):
        database.get_collection(RETIRED_LEGACY_INSTALL_KEYS).update_one(
            {"_id": install_key_digest(uid)}, {"$setOnInsert": {"retired": True}}, upsert=True,
        )


def account_cache_keys(user):
    keys = [str(user["uid"]), *uid_install_keys(user)]
    if user.get("manifest_token"):
        keys.append(user["manifest_token"])
    return list(dict.fromkeys(keys))


def clear_deleted_account(database, uid, keys):
    """Clean up a deleted user. Safe to repeat after an interrupted deletion."""
    database.get_collection("kitsu_user_grants").delete_one({"_id": uid})
    clear_accounts(database, {uid})
    database.get_collection("tracker_account_claims").delete_many({
        "$or": [{"old_uid": uid}, {"current_uid": uid}],
    })
    database.get_collection("recommendations_cache").delete_many({"$or": [{"uid": uid}, {"user_id": uid}]})
    database.get_collection("recommendation_themes").delete_one({"_id": uid})
    database.get_collection("custom_catalog_cache").delete_many({"owner_uid": uid})
    database.get_collection("sessions").delete_many({"data.user.uid": uid})
    for collection in ("user_watchlist_cache", "user_anime_status_cache", SIMKL_MEMBERSHIP_COLLECTION, "tracker_compare_cache"):
        database.get_collection(collection).delete_many({"uid": {"$in": keys}})
    database.get_collection("scrobble_debounce").delete_many({"canonical_uid": uid})
    for collection in ("player_sessions", "event_jobs", "episode_syncs"):
        database.get_collection(collection).delete_many({"uid": uid})

from app.services.db.install_links import install_key_digest, uid_install_keys
from app.services.db.playback_grants import clear_accounts
from app.services.simkl_membership import SIMKL_LIBRARY_COLLECTION, SIMKL_MEMBERSHIP_COLLECTION

RETIRED_LEGACY_INSTALL_KEYS = "retired_legacy_install_keys"
PENDING_DELETIONS = "pending_account_deletions"


def record_pending_deletion(database, uid, keys, simkl_refresh_token=None):
    """Written before an account is deleted, so an interrupted deletion can be finished at startup."""
    from datetime import UTC, datetime

    database.get_collection(PENDING_DELETIONS).replace_one(
        {"_id": uid},
        {"_id": uid, "keys": keys, "created_at": datetime.now(UTC)},
        upsert=True,
    )


def finish_pending_deletion(database, uid):
    database.get_collection(PENDING_DELETIONS).delete_one({"_id": uid})


def resume_pending_deletions(database, *, older_than_seconds=300) -> int:
    """Finish deletions a stopped worker left half done: remove the user (if still there) and its data."""
    from datetime import UTC, datetime, timedelta

    cutoff = datetime.now(UTC) - timedelta(seconds=older_than_seconds)
    finished = 0
    for job in database.get_collection(PENDING_DELETIONS).find({"created_at": {"$lt": cutoff}}):
        uid = job["_id"]
        retire_prefixed_install_key(database, uid)
        database.get_collection("users").delete_one({"uid": uid})
        clear_deleted_account(database, uid, job.get("keys") or [uid])
        finish_pending_deletion(database, uid)
        finished += 1
    return finished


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
        "$or": [{"old_uid": uid}, {"current_uid": uid}, {"account_uids": uid}],
    })
    database.get_collection("recommendations_cache").delete_many({"$or": [{"uid": uid}, {"user_id": uid}]})
    database.get_collection("recommendation_themes").delete_one({"_id": uid})
    database.get_collection("domain_notice_views").delete_one({"_id": uid})
    database.get_collection("custom_catalog_cache").delete_many({"owner_uid": uid})
    database.get_collection("sessions").delete_many({"data.user.uid": uid})
    for collection in ("user_watchlist_cache", "user_anime_status_cache", SIMKL_MEMBERSHIP_COLLECTION, SIMKL_LIBRARY_COLLECTION, "tracker_compare_cache"):
        database.get_collection(collection).delete_many({"uid": {"$in": keys}})
    database.get_collection("scrobble_debounce").delete_many({"canonical_uid": uid})
    for collection in ("player_sessions", "event_jobs", "episode_syncs", "resume_writes"):
        database.get_collection(collection).delete_many({"uid": uid})

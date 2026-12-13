"""Persist install-link rotation and its provider work in one user update."""
from datetime import UTC, datetime, timedelta
from hashlib import sha256
from secrets import token_hex, token_urlsafe

from pymongo.errors import DuplicateKeyError

from app.lib.log import get_logger

from .connection import db, users_collection
from .playback_grants import account_lock, exact_user, grants
from .users import legacy_uid_allowed, lookup_user_key, observed_user_fields, user_document_selector

logger = get_logger("auth")
DELIVERY = "install_link_delivery"
GENERATION = "install_link_generation"
STREMIO_REPLACEMENT = f"{DELIVERY}.stremio"
LEGACY_MIGRATION = "legacy_uid_migration"
LEGACY_STREMIO = f"{LEGACY_MIGRATION}.stremio"
STREMIO_ELIGIBLE = {
    "login_enabled": True, "can_manage_addons": True, "expired": {"$ne": True}, "push_enabled": {"$ne": False},
}


class ResetLimit(Exception):
    pass


class ResetConflict(Exception):
    pass


def mark_install_delivered(uid: str, provider: str) -> None:
    """A direct install put the current link in the app, so the link-reset notice is settled."""
    field = f"{DELIVERY}.{provider}"
    try:
        users_collection.update_one(
            {"uid": str(uid), f"{field}.status": {"$in": ["needs_reinstall", "failed", "pending"]}},
            {
                "$set": {f"{field}.status": "updated"},
                "$unset": {f"{field}.{key}": "" for key in ("job_id", "due_at", "attempts")},
            },
        )
    except Exception as error:
        logger.warning("Could not record the %s install: %s", provider, type(error).__name__)


def install_key_digest(key: str) -> str:
    return sha256(key.encode()).hexdigest()


def uid_install_keys(user: dict) -> list[str]:
    uid = str(user["uid"])
    candidates = [uid, f"al_{uid}", f"simkl_{uid}"]
    keys = []
    for key in candidates:
        resolved, lookup = lookup_user_key(key)
        if resolved and str(resolved["uid"]) == uid and lookup != "token":
            keys.append(key)
    return keys


def pending_replacement(grant: dict, digests: list[str], now: datetime) -> dict:
    return {
        "status": "pending", "job_id": token_hex(16), "link_id": grant["link_id"],
        "predecessors": digests, "due_at": now, "attempts": 0,
    }


def rotate_install_link(user: dict, *, now: datetime | None = None) -> str:
    now = (now or datetime.now(UTC)).replace(tzinfo=None)
    uid = str(user["uid"])
    before = user.get("manifest_token")
    timestamps = [stamp for stamp in user.get("install_link_resets", []) if stamp > now - timedelta(hours=1)]
    if len(timestamps) >= 3:
        raise ResetLimit()

    stremio = grants("stremio").find_one({"_id": uid})
    nuvio = grants("nuvio").find_one({"_id": uid}, {"_id": 1})
    stremio_state = {"status": "needs_reinstall" if stremio else "not_connected"}
    if (
        stremio and stremio.get("login_enabled") and stremio.get("can_manage_addons")
        and not stremio.get("expired") and stremio.get("push_enabled") is not False
    ):
        keys = uid_install_keys(user)
        if before:
            keys.append(before)
        previous = user.get(DELIVERY, {}).get("stremio", {}).get("predecessors", [])
        digests = list(dict.fromkeys([*previous, *(install_key_digest(key) for key in keys)]))[-16:]
        stremio_state = pending_replacement(stremio, digests, now)

    condition = {
        **user_document_selector(user),
        **observed_user_fields(user, ("manifest_token", "allow_legacy_uid", GENERATION, "install_link_resets")),
    }
    migration = user.get(LEGACY_MIGRATION, {}).get("stremio", {})
    for _ in range(3):
        token = token_urlsafe(24)
        try:
            fields = {
                "manifest_token": token, "allow_legacy_uid": False, GENERATION: token_hex(16),
                "install_link_resets": [*timestamps, now],
                DELIVERY: {"stremio": stremio_state, "nuvio": {"status": "needs_reinstall" if nuvio else "not_connected"}},
            }
            if migration.get("status") == "pending":
                fields[LEGACY_STREMIO] = {"status": "superseded", "link_id": migration["link_id"]}
            result = users_collection.update_one(condition, {"$set": fields})
        except DuplicateKeyError:
            continue
        if result.matched_count:
            if before:
                invalidate_revoked_token(before)
            return token
        break
    raise ResetConflict()


def invalidate_revoked_token(token: str) -> None:
    for name in ("user_watchlist_cache", "user_anime_status_cache"):
        try:
            db.get_collection(name).delete_many({"uid": token})
        except Exception as error:
            logger.warning("Could not clear revoked install-link cache: %s", type(error).__name__)


def legacy_migration_candidates() -> list[str]:
    eligible_grant = {f"stremio.{field}": rule for field, rule in STREMIO_ELIGIBLE.items()}
    rows = users_collection.aggregate([
        {"$match": {
            "is_guest": {"$ne": True},
            "$or": [{"manifest_token": {"$in": [None, ""]}}, {"allow_legacy_uid": True}],
            f"{STREMIO_REPLACEMENT}.status": {"$ne": "pending"},
        }},
        {"$lookup": {"from": "stremio_user_grants", "localField": "uid", "foreignField": "_id", "as": "stremio"}},
        {"$unwind": "$stremio"},
        {"$match": {
            **eligible_grant,
            "$expr": {"$ne": [{"$ifNull": [f"${LEGACY_STREMIO}.link_id", ""]}, "$stremio.link_id"]},
        }},
        {"$limit": 24},
        {"$project": {"uid": 1, "_id": 0}},
    ])
    return [row["uid"] for row in rows]


def prepare_legacy_migration(uid: str, now: datetime) -> dict | None:
    """Queue an existing Stremio link at most once for this grant's link ID."""
    with account_lock(uid):
        user = exact_user(uid)
        if not user or user.get("is_guest") or not legacy_uid_allowed(user):
            return None
        if user.get(DELIVERY, {}).get("stremio", {}).get("status") == "pending":
            return None
        grant = grants("stremio").find_one({"_id": uid, **STREMIO_ELIGIBLE}, {"link_id": 1})
        previous = user.get(LEGACY_MIGRATION, {}).get("stremio", {})
        if not grant or previous.get("status") == "pending" or previous.get("link_id") == grant["link_id"]:
            return None
        keys = uid_install_keys(user)
        if not keys:
            return None

        job = pending_replacement(grant, [install_key_digest(key) for key in keys], now)
        fields = {LEGACY_STREMIO: job}
        if not user.get("manifest_token"):
            fields.update(manifest_token=token_urlsafe(24), allow_legacy_uid=True)
        result = users_collection.update_one({
            **user_document_selector(user),
            **observed_user_fields(user, ("manifest_token", "allow_legacy_uid", GENERATION, LEGACY_MIGRATION)),
        }, {"$set": fields})
        if not result.matched_count:
            return None
        fields.pop(LEGACY_STREMIO)
        return {**user, **fields, LEGACY_MIGRATION: {"stremio": job}}

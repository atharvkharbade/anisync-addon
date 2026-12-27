"""Provider credentials, account binding, and lifecycle serialization."""
from contextlib import ExitStack, contextmanager, nullcontext
from datetime import UTC, datetime
from hashlib import sha256
from json import dumps
from secrets import token_hex, token_urlsafe

from pymongo.errors import DuplicateKeyError

from app.lib.log import get_logger

from .connection import db, users_collection
from .write_leases import claim_write_lease, release_write_lease

logger = get_logger("auth")
PROVIDERS = ("stremio", "nuvio")
TRACKER_FIELDS = {
    "mal": ("mal_id", "mal_access_token"),
    "anilist": ("anilist_id", "anilist_token"),
    "simkl": ("simkl_id", "simkl_access_token"),
}
AUTHORITY = "playback_login_authority"
HISTORY_CACHE = "playback_anime_history"
TRACKER_TRANSFERS = "tracker_account_transfers"


class LinkConflict(Exception):
    pass


class LoginNotConnected(LinkConflict):
    """The verified login isn't connected to the account whose config is being opened."""


def grants(provider: str):
    return db.get_collection(f"{provider}_user_grants")


def identity_digest(*parts) -> str:
    return sha256(dumps(parts, separators=(",", ":")).encode()).hexdigest()


def selector(grant: dict) -> dict:
    return {"_id": grant["_id"], "link_id": grant["link_id"]}


def exact_user(uid: str) -> dict | None:
    return users_collection.find_one({"uid": uid})


def transfer_in_progress(*uids, database=None):
    database = db if database is None else database
    condition = {"$in": list(uids)}
    job = database.get_collection(TRACKER_TRANSFERS).find_one({
        "$or": [{"winner.uid": condition}, {"loser.uid": condition}],
    }, {"_id": 1})
    return isinstance(job, dict)


def private_hint(email) -> str:
    local, separator, domain = (email[:320] if isinstance(email, str) else "").partition("@")
    if separator and local and domain:
        return f"{local[0]}***@{domain}"
    return ""


@contextmanager
def account_lock(uid: str, *, database=None):
    key = f"playback-account:{uid}"
    owner = claim_write_lease(key, duration=60, database=database)
    if not owner:
        raise LinkConflict()
    try:
        yield
    finally:
        try:
            release_write_lease(key, owner, database=database)
        except Exception:
            logger.warning("Playback account lease release failed")


def lock_accounts(stack: ExitStack, uids: set[str], database) -> None:
    for uid in sorted(uids):
        stack.enter_context(account_lock(uid, database=database))


def remember_tracker_authority(
    uid: str, user: dict, *, first: tuple[str, str] | None = None, trusted_link: tuple[str, str] | None = None,
) -> None:
    """Pin the tracker identities present before legacy session-based linking can change them."""
    identities = {
        provider: str(user[id_field])
        for provider, (id_field, token_field) in TRACKER_FIELDS.items()
        if user.get(id_field) and user.get(token_field)
    }
    if first:
        provider, tracker_id = first
        identities[provider] = tracker_id
    collection = db.get_collection(AUTHORITY)
    try:
        collection.update_one({"_id": uid}, {"$setOnInsert": {"ids": identities}}, upsert=True)
    except DuplicateKeyError:
        pass
    if trusted_link:
        provider, tracker_id = trusted_link
        collection.update_one({"_id": uid}, {"$set": {f"ids.{provider}": tracker_id}})


def tracker_authorities(uid: str) -> dict:
    document = db.get_collection(AUTHORITY).find_one({"_id": uid}) or {}
    return document.get("ids") or {}


def forget_tracker_authority(uid: str, provider: str) -> None:
    db.get_collection(AUTHORITY).update_one({"_id": uid}, {"$unset": {f"ids.{provider}": ""}})


def owns_account(user: dict, proof) -> bool:
    uid = str(user["uid"])
    if not isinstance(proof, dict) or proof.get("uid") != uid:
        return False
    provider = proof.get("provider")
    identity = proof.get("identity")
    if not identity:
        return False
    if provider in PROVIDERS:
        return bool(grants(provider).find_one(
            {"_id": uid, "identity": identity, "login_enabled": True}, {"_id": 1},
        ))
    if provider in TRACKER_FIELDS:
        id_field, token_field = TRACKER_FIELDS[provider]
        if not user.get(token_field) or str(user.get(id_field)) != identity:
            return False
        return tracker_authorities(uid).get(provider) == identity
    if provider == "kitsu":
        from app.services.db.kitsu_grants import get_kitsu_grant
        grant = get_kitsu_grant(user)
        return bool(grant and str(user.get("kitsu_user_id")) == identity)
    return False


def fallback_proof(user: dict) -> dict | None:
    """Return a valid ownership proof for any remaining active provider on this account."""
    if not isinstance(user, dict) or not user.get("uid") or user.get("is_guest"):
        return None
    uid = str(user["uid"])
    for provider, (id_field, token_field) in TRACKER_FIELDS.items():
        identity = str(user.get(id_field) or "").strip()
        if user.get(token_field) and identity:
            candidate = {"uid": uid, "provider": provider, "identity": identity}
            if owns_account(user, candidate):
                return candidate
    kitsu_id = str(user.get("kitsu_user_id") or "").strip()
    if kitsu_id:
        candidate = {"uid": uid, "provider": "kitsu", "identity": kitsu_id}
        if owns_account(user, candidate):
            return candidate
    for provider in PROVIDERS:
        try:
            grant = grants(provider).find_one({"_id": uid, "login_enabled": True}, {"identity": 1})
        except Exception:
            grant = None
        if isinstance(grant, dict) and grant.get("identity"):
            candidate = {"uid": uid, "provider": provider, "identity": grant["identity"]}
            if owns_account(user, candidate):
                return candidate
    return None


def _new_user(uid: str) -> dict:
    return {
        "uid": uid, "manifest_token": token_urlsafe(24), "allow_legacy_uid": False,
        "created_at": datetime.now(UTC).replace(tzinfo=None), "enable_catalogs": True,
        "enable_recommendations": False, "enable_discovery_catalogs": False, "sync_unlisted": True,
        "tracking_events_enabled": True, "tracking_events_revision": token_hex(12),
        "show_filler_tags": False, "show_recap_tags": False, "show_airing_in_synopsis": False, "show_tracking_in_synopsis": False,
    }


def source_links(uid: str) -> dict[str, str]:
    links = {}
    for provider in PROVIDERS:
        grant = grants(provider).find_one({"_id": uid}, {"link_id": 1})
        if isinstance(grant, dict) and grant.get("link_id"):
            links[provider] = grant["link_id"]
    return links


def _invalidate_history(uid: str, provider: str, old: dict | None, *, discard: bool = False) -> None:
    recommendations = db.get_collection("recommendations_cache")
    if discard:
        # An explicit disconnect or profile change removes derived titles and invalidates any worker lease.
        from app.services.recommendations.themes import clear_theme_items

        recommendations.delete_many({"uid": uid})
        clear_theme_items(uid, db)
    else:
        recommendations.update_one(
            {"uid": uid}, {"$unset": {"settings_signature": "", "lease_owner": "", "lease_until": ""}},
        )
    if old:
        db.get_collection(HISTORY_CACHE).delete_many({"uid": uid, "provider": provider, "link_id": old["link_id"]})
        db.get_collection("watched_push_state").delete_one({"_id": f"{provider}:{uid}", "link_id": old["link_id"]})


def bind(
    provider: str, identity: str, fields: dict, target: str | None, proof,
    *, expected_signin_uid: str | None = None, locked: bool = False,
) -> tuple[str, bool, bool]:
    """Return canonical UID, whether it was provisioned, and whether this connection is a sign-in."""
    if provider == "stremio":
        # An account-choice claim saved before v2.0.5 can still hold plain credentials.
        from app.services.stremio_credentials import seal

        fields = seal(fields)
    collection = grants(provider)
    owned = collection.find_one({"identity": identity}, {"login_enabled": 1})
    if expected_signin_uid and (not owned or owned["_id"] != expected_signin_uid or not owned.get("login_enabled")):
        raise LoginNotConnected()
    if owned and (target and owned["_id"] != target or not target and not owned.get("login_enabled")):
        raise LinkConflict()
    uid = str(target or (owned or {}).get("_id") or f"{provider}_{identity[:40]}")
    if not target and not owned and exact_user(uid):
        # The identity's derived account exists but no longer has this login (it was disconnected).
        # Signing in again must not re-enter it without proof; start a separate account instead.
        uid = f"{provider}_{identity[:24]}{token_hex(8)}"
    with (nullcontext() if locked else account_lock(uid)):
        user = exact_user(uid)
        if not user and transfer_in_progress(uid):
            raise LinkConflict()
        old = collection.find_one({"_id": uid})
        if target and (not user or user.get("is_guest")):
            raise LinkConflict()
        if not target and owned and (not old or not user and uid != f"{provider}_{identity[:40]}"):
            raise LinkConflict()
        if not target and not owned and (user or old):
            raise LinkConflict()
        if not target and old and (old["identity"] != identity or not old.get("login_enabled")):
            raise LinkConflict()
        if expected_signin_uid and not user:
            raise LinkConflict()
        if target and not owns_account(user, proof):
            raise LinkConflict()
        enabled = True
        now = datetime.now(UTC)
        same_profile = bool(old and old["identity"] == identity)
        grant = {
            "_id": uid, "identity": identity, "link_id": old["link_id"] if same_profile else token_hex(16),
            "login_enabled": enabled, "connected_at": (old or {}).get("connected_at", now), "updated_at": now, **fields,
        }
        if same_profile:
            # A fresh sign-in to the same profile only replaces its credentials: keep watched-sync consent,
            # progress and push state.
            grant.update({key: value for key, value in old.items() if key.startswith(("watched_", "push_"))})
        elif provider == "stremio" and old:
            for key in ("push_enabled", "push_attempted_at"):
                if key in old:
                    grant[key] = old[key]
        try:
            if old:
                if not collection.replace_one(selector(old), grant).matched_count:
                    raise LinkConflict()
            else:
                collection.insert_one(grant)
        except DuplicateKeyError:
            raise LinkConflict() from None

        if not user:
            try:
                users_collection.update_one({"uid": uid}, {"$setOnInsert": _new_user(uid)}, upsert=True)
                if not exact_user(uid):
                    raise LinkConflict()
            except Exception:
                collection.delete_one(selector(grant))
                raise
        if same_profile:
            db.get_collection("recommendations_cache").update_one(
                {"uid": uid}, {"$unset": {"settings_signature": "", "lease_owner": "", "lease_until": ""}},
            )
        else:
            _invalidate_history(uid, provider, old, discard=bool(old))
        return uid, user is None, enabled


def unlink(provider: str, uid: str, proof) -> dict | None:
    with account_lock(uid):
        user = exact_user(uid)
        if not user or user.get("is_guest"):
            raise LinkConflict()
        grant = grants(provider).find_one({"_id": uid})
        if not owns_account(user, proof):
            raise LinkConflict()
        if grant:
            removed = grants(provider).find_one_and_delete(selector(grant))
            if removed:
                _invalidate_history(uid, provider, removed, discard=True)
            return removed
        return None


def expire(provider: str, grant: dict, *, conditions: dict | None = None) -> None:
    grants(provider).update_one(
        {**selector(grant), **(conditions or {})}, {"$set": {"expired": True, "expired_at": datetime.now(UTC)}},
    )


def has_login(uid: str, *, database=None) -> bool:
    database = db if database is None else database
    return any(isinstance(
        database.get_collection(f"{provider}_user_grants").find_one({"_id": uid, "login_enabled": True}, {"_id": 1}),
        dict,
    ) for provider in PROVIDERS)


def clear_accounts(database, uids: set[str]) -> None:
    condition = {"_id": {"$in": sorted(uids)}}
    for provider in PROVIDERS:
        database.get_collection(f"{provider}_user_grants").delete_many(condition)
        database.get_collection(f"{provider}_signin_attempts").delete_many({"target_uid": condition["_id"]})
    database.get_collection(AUTHORITY).delete_many(condition)
    database.get_collection("tracker_signin_attempts").delete_many({"target_uid": condition["_id"]})
    database.get_collection(HISTORY_CACHE).delete_many({"uid": condition["_id"]})
    database.get_collection("watched_push_state").delete_many({"uid": condition["_id"]})

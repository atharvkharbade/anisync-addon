"""Resume authorized account transfers across single-document Mongo writes."""

import time
from contextlib import ExitStack, contextmanager
from datetime import UTC, datetime

from app.lib.simkl_credentials import SIMKL_V2_GRANT_FIELDS
from app.routes.auth.helpers import (
    _PREFIXES,
    TrackerAccountConflict,
    _identity_query,
    apply_verified_tracker,
    save_tracker_connection,
)
from app.services.db import db
from app.services.db.account_cleanup import account_cache_keys, clear_deleted_account, retire_prefixed_install_key
from app.services.db.kitsu_grants import claim_kitsu_lease, release_kitsu_lease
from app.services.db.playback_grants import (
    PROVIDERS,
    TRACKER_FIELDS,
    TRACKER_TRANSFERS,
    LinkConflict,
    account_lock,
    exact_user,
    grants,
    identity_digest,
    lock_accounts,
    remember_tracker_authority,
    tracker_authorities,
)
from app.services.db.playback_grants import (
    transfer_in_progress as _transfer_in_progress,
)
from app.services.db.users import observed_user_fields, user_document_selector
from app.services.simkl_auth import schedule_simkl_revocation
from app.services.simkl_membership import SIMKL_MEMBERSHIP_COLLECTION

TRANSFERS = TRACKER_TRANSFERS
_PROFILE_FIELDS = {
    "mal": ("name", "mal_picture", "mal_refresh_token", "mal_expires_at", "mal_refresh_lock_owner"),
    "anilist": ("anilist_username", "anilist_picture"),
    "simkl": ("simkl_username", "simkl_avatar", *SIMKL_V2_GRANT_FIELDS, "simkl_refresh_lock_owner"),
}


def tracker_identity_key(provider, identity):
    return f"tracker:{identity_digest(provider, identity)}"


def tracker_slots(user):
    """Return the occupied slots, including identities recoverable by fresh sign-in."""
    pins = tracker_authorities(str(user["uid"]))
    slots = {}
    for provider, (id_field, token_field) in TRACKER_FIELDS.items():
        prefix = _PREFIXES.get(provider)
        legacy = user["uid"].removeprefix(prefix) if prefix and user["uid"].startswith(prefix) else None
        identity = user.get(id_field) or pins.get(provider) or legacy
        if identity or user.get(token_field):
            slots[provider] = str(identity) if identity else None
    return slots


def identity_keys(slots):
    return {tracker_identity_key(provider, identity) for provider, identity in slots.items() if identity}


def account_connections(user):
    connections = {}
    for provider in PROVIDERS:
        grant = grants(provider).find_one({"_id": user["uid"]}, {"link_id": 1, "login_enabled": 1})
        if grant:
            connections[provider] = [grant.get("link_id"), bool(grant.get("login_enabled"))]
    kitsu = db.get_collection("kitsu_user_grants").find_one({"_id": user["uid"]}, {"link_id": 1})
    if kitsu:
        # /signin-kitsu accepts a linked Kitsu account, so it counts as a working login.
        can_sign_in = bool(user.get("kitsu_user_id")) and kitsu.get("link_id") == user.get("kitsu_link_id")
        connections["kitsu"] = [kitsu.get("link_id"), can_sign_in]
    return connections


def transfer_in_progress(*uids):
    return _transfer_in_progress(*uids, database=db)


@contextmanager
def transfer_locks(keys, accounts, kitsu_uid=None):
    with ExitStack() as stack:
        for key in sorted(keys):
            stack.enter_context(account_lock(key))
        lock_accounts(stack, set(accounts), db)
        if kitsu_uid:
            key = f"link:{kitsu_uid}"
            owner = claim_kitsu_lease(key)
            if not owner:
                raise LinkConflict()
            stack.callback(release_kitsu_lease, key, owner)
        yield


def ensure_movable(user, moves):
    for provider in moves:
        until = user.get(f"{provider}_refresh_lock_until")
        # Refresh leases store a Unix timestamp; an expired one (from a stopped worker) doesn't block.
        if isinstance(until, (int, float)) and until > time.time():
            raise LinkConflict()
        if isinstance(until, datetime) and until.replace(tzinfo=UTC) > datetime.now(UTC):
            raise LinkConflict()


def _move_fields(user, provider, identity):
    id_field, token_field = TRACKER_FIELDS[provider]
    fields = {id_field: identity}
    for field in (token_field, *_PROFILE_FIELDS[provider], f"{provider}_token_expired", f"{provider}_expired_at"):
        if field in user and not field.endswith("_lock_owner"):
            fields[field] = user[field]
    return fields


def prepare_transfer(claim, winner, loser, action, moves, keys):
    provider = claim["provider"]
    guards = {"manifest_token", "kitsu_link_id"}
    for tracker, fields in TRACKER_FIELDS.items():
        guards.update((*fields, *_PROFILE_FIELDS[tracker]))
    job = {
        "_id": claim["_id"], "action": action, "keys": sorted(keys),
        "winner": user_document_selector(winner), "loser": user_document_selector(loser),
        "loser_fields": {field: loser[field] for field in guards if field in loser},
        "loser_slots": tracker_slots(loser), "loser_connections": account_connections(loser),
        "loser_guard_fields": sorted(guards), "cache_keys": account_cache_keys(loser),
        "provider": provider, "tracker_id": claim["tracker_id"],
        "moves": {tracker: _move_fields(loser, tracker, identity) for tracker, identity in moves.items()},
    }
    if action == "keep":
        job["fields"] = claim["fields"]
        job["replaced_simkl_refresh"] = winner.get("simkl_refresh_token") if provider == "simkl" else None
    db.get_collection(TRANSFERS).insert_one(job)
    return job


def invalidate_transfer_caches(user):
    keys = {"$in": account_cache_keys(user)}
    for collection in ("user_watchlist_cache", "user_anime_status_cache", SIMKL_MEMBERSHIP_COLLECTION, "tracker_compare_cache"):
        db.get_collection(collection).delete_many({"uid": keys})
    uid = str(user["uid"])
    db.get_collection("recommendations_cache").delete_many({"$or": [{"uid": uid}, {"user_id": uid}]})
    db.get_collection("recommendation_themes").delete_one({"_id": uid})


def _attach_tracker(winner, provider, fields, *, moving):
    identity = fields[TRACKER_FIELDS[provider][0]]
    foreign = {**_identity_query(provider, identity), "uid": {"$ne": winner["uid"]}}
    if db.get_collection("users").find_one(foreign, {"_id": 1}):
        raise TrackerAccountConflict()
    updated = winner.copy()
    if moving:
        current = tracker_slots(winner)
        if provider in current and current[provider] != identity:
            raise TrackerAccountConflict()
        # An earlier attempt may have applied this move before its pin was written.
        if str(winner.get(TRACKER_FIELDS[provider][0])) != identity:
            updated.update(fields)
    else:
        apply_verified_tracker(updated, provider, fields)
    if not save_tracker_connection(provider, winner, updated):
        raise TrackerAccountConflict()
    remember_tracker_authority(winner["uid"], updated, trusted_link=(provider, identity))
    return updated


def _delete_loser(job, winner, users, transfers):
    selector = job["loser"]
    loser = exact_user(selector["uid"])
    if loser is None:
        return
    if not users.find_one(selector, {"_id": 1}):
        raise TrackerAccountConflict()
    if (
        job["loser_slots"] != tracker_slots(loser)
        or job["loser_connections"] != account_connections(loser)
        or not _can_attach_moves(job, winner, users)
    ):
        transfers.delete_one({"_id": job["_id"]})
        raise TrackerAccountConflict()
    guards = observed_user_fields(job["loser_fields"], job["loser_guard_fields"])
    retire_prefixed_install_key(db, selector["uid"])
    if users.delete_one({**selector, **guards}).deleted_count:
        return
    if users.find_one(selector):
        # No deletion occurred. Fresh sign-in can use both accounts as before.
        transfers.delete_one({"_id": job["_id"]})
    raise TrackerAccountConflict()


def _can_attach_moves(job, winner, users):
    slots = tracker_slots(winner)
    for provider, fields in job["moves"].items():
        identity = fields[TRACKER_FIELDS[provider][0]]
        matches = list(users.find(_identity_query(provider, identity)).limit(2))
        if provider in slots or len(matches) != 1 or matches[0]["_id"] != job["loser"]["_id"]:
            return False
    return True


def complete_transfer(job):
    """Run while holding the identity and account locks. Every write can be retried."""
    users = db.get_collection("users")
    transfers = db.get_collection(TRANSFERS)
    winner = users.find_one(job["winner"])
    if winner is None:
        transfers.delete_one({"_id": job["_id"]})
        raise TrackerAccountConflict()
    _delete_loser(job, winner, users, transfers)
    clear_deleted_account(db, job["loser"]["uid"], job["cache_keys"])

    if job["action"] == "keep":
        winner = _attach_tracker(winner, job["provider"], job["fields"], moving=False)
    for provider, fields in job["moves"].items():
        winner = _attach_tracker(winner, provider, fields, moving=True)
    invalidate_transfer_caches(winner)

    discarded = {job["loser_fields"].get("simkl_refresh_token"), job.get("replaced_simkl_refresh")}
    discarded.discard(winner.get("simkl_refresh_token"))
    discarded.discard(None)
    if discarded:
        schedule_simkl_revocation(*discarded)
    transfers.delete_one({"_id": job["_id"]})
    return winner


@contextmanager
def tracker_signin_lock(key, lock):
    """Finish a saved transfer before resolving an affected freshly verified identity."""
    transfers = db.get_collection(TRANSFERS)
    while True:
        with lock(key):
            if not isinstance(transfers.find_one({"keys": key}, {"_id": 1}), dict):
                yield
                return

        job = transfers.find_one({"keys": key})
        if not job:
            continue
        loser = job["loser"]["uid"]
        with transfer_locks(job["keys"], (job["winner"]["uid"], loser), loser):
            current = transfers.find_one({"_id": job["_id"]})
            if current:
                try:
                    complete_transfer(current)
                except TrackerAccountConflict:
                    if transfers.find_one({"_id": job["_id"]}, {"_id": 1}):
                        raise

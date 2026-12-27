"""Resume authorized account transfers across single-document Mongo writes."""

import asyncio
import time
from contextlib import ExitStack, contextmanager
from datetime import UTC, datetime, timedelta

from app.lib.log import get_logger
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
from app.services.db.kitsu_grants import (
    KITSU_USER_FIELDS,
    _link_kitsu,
    claim_kitsu_lease,
    get_kitsu_grant,
    invalidate_kitsu_cache,
    release_kitsu_lease,
)
from app.services.db.playback_grants import (
    PROVIDERS,
    TRACKER_FIELDS,
    TRACKER_TRANSFERS,
    LinkConflict,
    _invalidate_history,
    account_lock,
    bind,
    exact_user,
    fallback_proof,
    forget_tracker_authority,
    grants,
    identity_digest,
    lock_accounts,
    remember_tracker_authority,
    tracker_authorities,
)
from app.services.db.playback_grants import (
    selector as grant_selector,
)
from app.services.db.playback_grants import (
    transfer_in_progress as _transfer_in_progress,
)
from app.services.db.tokens import _usable_mal_token, _usable_simkl_token
from app.services.db.users import observed_user_fields, user_document_selector
from app.services.db.write_leases import claim_write_lease, release_write_lease, renew_write_lease
from app.services.secret_fields import has_unreadable
from app.services.simkl_auth import collect_simkl_revocations, schedule_simkl_revocation
from app.services.simkl_membership import SIMKL_LIBRARY_COLLECTION, SIMKL_MEMBERSHIP_COLLECTION
from app.services.stremio_credentials import seal

logger = get_logger("auth")
TRANSFERS = TRACKER_TRANSFERS
_SWEEP_LEASE_KEY = "sweep:stale_tracker_transfers"
_SWEEP_LEASE_SECONDS = 120
_SWEEP_INTERVAL_SECONDS = 600
_PROFILE_FIELDS = {
    "mal": ("name", "mal_picture", "mal_refresh_token", "mal_expires_at", "mal_refresh_lock_owner"),
    "anilist": ("anilist_username", "anilist_picture"),
    "simkl": ("simkl_username", "simkl_avatar", *SIMKL_V2_GRANT_FIELDS, "simkl_refresh_lock_owner"),
}
_TRACKER_CLEAR_FIELDS = {
    "mal": (
        *TRACKER_FIELDS["mal"], *_PROFILE_FIELDS["mal"],
        "mal_refresh_lock_until", "mal_token_expired", "mal_expired_at",
        "mal_consecutive_auth_errors", "mal_last_auth_error_at", "mal_enabled", "mal_sync_progress",
    ),
    "anilist": (
        *TRACKER_FIELDS["anilist"], *_PROFILE_FIELDS["anilist"],
        "anilist_token_expired", "anilist_expired_at", "anilist_consecutive_auth_errors",
        "anilist_last_auth_error_at", "anilist_enabled", "anilist_sync_progress",
    ),
    "simkl": (
        *TRACKER_FIELDS["simkl"], *_PROFILE_FIELDS["simkl"],
        "simkl_token_expired", "simkl_expired_at", "simkl_refresh_lock_until",
        "simkl_refresh_lock_owner", "simkl_last_auth_error_at", "simkl_consecutive_auth_errors",
        "simkl_enabled", "simkl_sync_progress",
    ),
}
_PICTURE_FIELDS = (
    ("mal", "mal_picture"),
    ("anilist", "anilist_picture"),
    ("simkl", "simkl_avatar"),
    ("kitsu", "kitsu_avatar"),
)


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
        kitsu_targets = (kitsu_uid,) if isinstance(kitsu_uid, str) else tuple(kitsu_uid or ())
        for uid in sorted({target for target in kitsu_targets if target}):
            key = f"link:{uid}"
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


def _tracker_choices(user, provider):
    """Whether the tracker and its progress sync are on. The account it moves to may have kept an old "off"."""
    return {field: bool(user.get(field, True)) for field in (f"{provider}_enabled", f"{provider}_sync_progress")}


def _move_fields(user, provider, identity):
    id_field, token_field = TRACKER_FIELDS[provider]
    fields = {id_field: identity}
    for field in (token_field, *_PROFILE_FIELDS[provider], f"{provider}_token_expired", f"{provider}_expired_at"):
        if field in user and not field.endswith("_lock_owner"):
            fields[field] = user[field]
    return fields | _tracker_choices(user, provider)


def _utc_now() -> datetime:
    return datetime.now(UTC).replace(tzinfo=None)


def prepare_transfer(claim, winner, loser, action, moves, keys, *, shared=None, step=None):
    """Save a transfer. `shared` trackers also leave the loser, because the winner has them too.

    With `step` (position, total) it is one of several that belong together: the caller saves them all at once, and
    only the last one gives the winner the tracker, after every other account has given it up.
    """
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
        "created_at": _utc_now(),
    }
    if shared:
        job["shared"] = shared
    if step:
        job.update(batch=claim["_id"], step=step[0])
    if step and step[0] < step[1]:
        job["_id"] = f"{claim['_id']}:{step[0]}"
        job["fields"] = None
    elif action in ("keep", "move"):
        # A claim saved before v2.0.5 can still hold a plain Stremio key.
        job["fields"] = seal(claim["fields"]) if provider == "stremio" else claim["fields"]
        if provider in TRACKER_FIELDS and tracker_slots(winner).get(provider) != str(claim["tracker_id"]):
            # The tracker is new to this account, so it arrives the way it was set up on the other one.
            choices = _tracker_choices(loser, provider)
            choices[f"{provider}_enabled"] |= bool(loser.get(f"{provider}_token_expired"))
            job["fields"] = {**claim["fields"], **choices}
        job["replaced_simkl_refresh"] = winner.get("simkl_refresh_token") if provider == "simkl" else None
    if not step:
        db.get_collection(TRANSFERS).insert_one(job)
    return job


def _discard(transfers, job):
    """Drop a transfer that can't go ahead, with the ones that depend on it."""
    transfers.delete_many({"batch": job["batch"]} if job.get("batch") else {"_id": job["_id"]})


def _in_order(jobs):
    return sorted(jobs, key=lambda job: job.get("step") or 0)


def login_works(user, provider):
    token = user.get(TRACKER_FIELDS[provider][1])
    if not token or has_unreadable([token]) or user.get(f"{provider}_token_expired"):
        return False
    return bool({"mal": _usable_mal_token, "simkl": _usable_simkl_token}.get(provider, lambda _: token)(user))


def invalidate_transfer_caches(user):
    keys = {"$in": account_cache_keys(user)}
    for collection in ("user_watchlist_cache", "user_anime_status_cache", SIMKL_MEMBERSHIP_COLLECTION, SIMKL_LIBRARY_COLLECTION, "tracker_compare_cache"):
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
        _discard(transfers, job)
        raise TrackerAccountConflict()
    guards = observed_user_fields(job["loser_fields"], job["loser_guard_fields"])
    retire_prefixed_install_key(db, selector["uid"])
    if users.delete_one({**selector, **guards}).deleted_count:
        return
    if users.find_one(selector):
        # No deletion occurred. Fresh sign-in can use both accounts as before.
        _discard(transfers, job)
    raise TrackerAccountConflict()


def _can_attach_moves(job, winner, users):
    slots = tracker_slots(winner)
    for provider, fields in job["moves"].items():
        identity = fields[TRACKER_FIELDS[provider][0]]
        matches = list(users.find(_identity_query(provider, identity)).limit(2))
        if provider in slots or len(matches) != 1 or matches[0]["_id"] != job["loser"]["_id"]:
            return False
    return True


def _attach_kitsu(winner, tracker_id, payload):
    if str(winner.get("kitsu_user_id") or "") == tracker_id and get_kitsu_grant(winner):
        return winner
    previous = get_kitsu_grant(winner)
    if not _link_kitsu(winner, payload["profile"], payload["fields"], previous):
        raise TrackerAccountConflict()
    return exact_user(winner["uid"]) or winner


def _attach_playback(winner, provider, identity, fields):
    proof = fallback_proof(winner)
    if not proof:
        raise TrackerAccountConflict()
    bind(provider, identity, fields, str(winner["uid"]), proof, locked=True)
    return exact_user(winner["uid"]) or winner


def _remaining_picture(user: dict, exclude: str | None = None) -> str:
    for key, field in _PICTURE_FIELDS:
        if key != exclude and user.get(field):
            return user[field]
    return ""


def _detach_kitsu(source, tracker_id, users):
    grant = db.get_collection("kitsu_user_grants").find_one({"_id": source["uid"]})
    if str(source.get("kitsu_user_id") or "") != tracker_id and not grant:
        return
    removed = db.get_collection("kitsu_user_grants").find_one_and_delete({"_id": source["uid"]})
    updates = {"$unset": dict.fromkeys((*KITSU_USER_FIELDS, "last_sync.kitsu"), "")}
    if source.get("picture") and source.get("picture") == source.get("kitsu_avatar"):
        fallback = _remaining_picture(source, exclude="kitsu")
        if fallback:
            updates["$set"] = {"picture": fallback}
        else:
            updates["$unset"]["picture"] = ""
    users.update_one({"_id": source["_id"], "uid": source["uid"]}, updates)
    link_id = (removed or {}).get("link_id") or source.get("kitsu_link_id")
    if link_id:
        invalidate_kitsu_cache(str(source["uid"]), link_id, tracker_id)


def _detach_playback(source, provider, tracker_id):
    grant = grants(provider).find_one({"_id": source["uid"]})
    if not grant or grant.get("identity") != tracker_id:
        return
    removed = grants(provider).find_one_and_delete(grant_selector(grant))
    if removed:
        _invalidate_history(source["uid"], provider, removed, discard=True)


def _detach_tracker(source, provider, tracker_id, users):
    if tracker_slots(source).get(provider) == tracker_id:
        original = source.copy()
        updated = source.copy()
        for field in _TRACKER_CLEAR_FIELDS[provider]:
            updated.pop(field, None)
        fallback = _remaining_picture(updated, exclude=provider)
        if fallback:
            updated["picture"] = fallback
        else:
            updated.pop("picture", None)
        if not save_tracker_connection(provider, original, updated):
            raise TrackerAccountConflict()
        users.update_one({"_id": source["_id"], "uid": source["uid"]}, {"$unset": {f"last_sync.{provider}": ""}})
    if tracker_authorities(str(source["uid"])).get(provider) == tracker_id:
        forget_tracker_authority(str(source["uid"]), provider)


def _detach_source(job, users, transfers):
    selector = job["loser"]
    source = users.find_one(selector)
    if source is None:
        _discard(transfers, job)
        raise TrackerAccountConflict()
    if not job.get("detaching"):
        if job["loser_slots"] != tracker_slots(source) or job["loser_connections"] != account_connections(source):
            _discard(transfers, job)
            raise TrackerAccountConflict()
        transfers.update_one({"_id": job["_id"]}, {"$set": {"detaching": True}})
    provider, tracker_id = job["provider"], job["tracker_id"]
    if provider == "kitsu":
        _detach_kitsu(source, tracker_id, users)
    elif provider in PROVIDERS:
        _detach_playback(source, provider, tracker_id)
    else:
        _detach_tracker(source, provider, tracker_id, users)
        for shared, identity in (job.get("shared") or {}).items():
            _detach_tracker(users.find_one(selector) or source, shared, identity, users)
    invalidate_transfer_caches(source)


def complete_transfer(job):
    """Run while holding the identity and account locks. Every write can be retried."""
    users = db.get_collection("users")
    transfers = db.get_collection(TRANSFERS)
    winner = users.find_one(job["winner"])
    if winner is None:
        _discard(transfers, job)
        raise TrackerAccountConflict()
    if has_unreadable([job.get("fields"), job["moves"]]):
        # Stop before anything is removed; the job stays saved and is tried again.
        raise TrackerAccountConflict()
    shared = job.get("shared") or {}
    if (
        shared and not job.get("detaching") and users.find_one(job["loser"], {"_id": 1})
        and not all(tracker_slots(winner).get(key) == value and login_works(winner, key) for key, value in shared.items())
    ):
        # The winner lost one of these logins meanwhile, so the loser may hold the only one left.
        _discard(transfers, job)
        raise TrackerAccountConflict()
    if job["action"] == "move":
        _detach_source(job, users, transfers)
    else:
        _delete_loser(job, winner, users, transfers)
        clear_deleted_account(db, job["loser"]["uid"], job["cache_keys"])

    if job["action"] in ("keep", "move") and job["fields"]:
        if job["provider"] == "kitsu":
            winner = _attach_kitsu(winner, job["tracker_id"], job["fields"])
        elif job["provider"] in PROVIDERS:
            winner = _attach_playback(winner, job["provider"], job["tracker_id"], job["fields"])
        else:
            winner = _attach_tracker(winner, job["provider"], job["fields"], moving=False)
    for provider, fields in job["moves"].items():
        winner = _attach_tracker(winner, provider, fields, moving=True)
    invalidate_transfer_caches(winner)

    discarded = {job.get("replaced_simkl_refresh")}
    if job["action"] != "move" or job["provider"] == "simkl" or "simkl" in shared:
        discarded.add(job["loser_fields"].get("simkl_refresh_token"))
    discarded.discard(winner.get("simkl_refresh_token"))
    discarded.discard(None)
    if discarded:
        schedule_simkl_revocation(*discarded)
    transfers.delete_one({"_id": job["_id"]})
    return winner


def _job_lock_args(job):
    winner = job["winner"]["uid"]
    loser = job["loser"]["uid"]
    kitsu_targets = (winner, loser) if job.get("provider") == "kitsu" else loser
    return job["keys"], (winner, loser), kitsu_targets


def _resume_transfer_job(job, transfers) -> bool:
    """Lock, re-read, and complete a saved transfer job. Returns True when completed."""
    keys, accounts, kitsu_targets = _job_lock_args(job)
    with transfer_locks(keys, accounts, kitsu_targets):
        current = transfers.find_one({"_id": job["_id"]})
        if not current:
            return False
        complete_transfer(current)
        return True


def resume_stale_transfers(older_than_seconds: int = 300, *, revocations: set[str] | None = None) -> int:
    """Finish saved tracker transfers left behind by interrupted requests.

    Pass `revocations` when running in a worker thread: discarded Simkl grants are added to it so the
    caller can revoke them on the event loop.
    """
    if revocations is not None:
        with collect_simkl_revocations(revocations):
            return resume_stale_transfers(older_than_seconds)
    owner = claim_write_lease(_SWEEP_LEASE_KEY, duration=_SWEEP_LEASE_SECONDS, database=db)
    if not owner:
        return 0
    finished = 0
    try:
        transfers = db.get_collection(TRANSFERS)
        cutoff = _utc_now() - timedelta(seconds=older_than_seconds)
        query = {
            "$or": [
                {"created_at": {"$exists": False}},
                {"created_at": None},
                {"created_at": {"$lt": cutoff}},
            ],
        }
        for job in _in_order(transfers.find(query)):
            if not renew_write_lease(_SWEEP_LEASE_KEY, owner, _SWEEP_LEASE_SECONDS, database=db):
                logger.warning("Stale tracker transfer sweep lost its lease")
                break
            try:
                if _resume_transfer_job(job, transfers):
                    finished += 1
            except (TrackerAccountConflict, LinkConflict) as error:
                winner_uid = (job.get("winner") or {}).get("uid") if isinstance(job, dict) else None
                loser_uid = (job.get("loser") or {}).get("uid") if isinstance(job, dict) else None
                logger.warning(
                    "Stale tracker transfer deferred (%s, provider=%s, action=%s, winner=%s, loser=%s)",
                    type(error).__name__,
                    job.get("provider") if isinstance(job, dict) else None,
                    job.get("action") if isinstance(job, dict) else None,
                    identity_digest(winner_uid)[:12] if winner_uid else "unknown",
                    identity_digest(loser_uid)[:12] if loser_uid else "unknown",
                )
            except Exception:
                logger.exception(
                    "Stale tracker transfer failed (provider=%s, action=%s)",
                    job.get("provider") if isinstance(job, dict) else None,
                    job.get("action") if isinstance(job, dict) else None,
                )
        return finished
    finally:
        try:
            release_write_lease(_SWEEP_LEASE_KEY, owner, database=db)
        except Exception as error:
            logger.warning("Stale transfer sweep lease release failed: %s", type(error).__name__)


async def run_stale_transfer_sweep(older_than_seconds: int = 300) -> int:
    """Run the sweep in a worker thread, then revoke discarded Simkl grants back on the event loop."""
    revocations: set[str] = set()
    try:
        return await asyncio.to_thread(
            resume_stale_transfers, older_than_seconds=older_than_seconds, revocations=revocations,
        )
    finally:
        if revocations:
            schedule_simkl_revocation(*revocations)


async def sweep_stale_transfers(
    interval_seconds: int = _SWEEP_INTERVAL_SECONDS,
    *,
    older_than_seconds: int = 300,
) -> None:
    while True:
        await asyncio.sleep(interval_seconds)
        try:
            await run_stale_transfer_sweep(older_than_seconds)
        except Exception:
            logger.exception("Stale tracker transfer sweep failed")


@contextmanager
def tracker_signin_lock(key, lock):
    """Finish a saved transfer before resolving an affected freshly verified identity."""
    transfers = db.get_collection(TRANSFERS)
    while True:
        with lock(key):
            if not isinstance(transfers.find_one({"keys": key}, {"_id": 1}), dict):
                yield
                return

        job = next(iter(_in_order(transfers.find({"keys": key}))), None)
        if not job:
            continue
        try:
            _resume_transfer_job(job, transfers)
        except TrackerAccountConflict:
            if transfers.find_one({"_id": job["_id"]}, {"_id": 1}):
                raise

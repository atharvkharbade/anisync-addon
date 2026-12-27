import secrets
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from urllib.parse import urlsplit

from quart import request

from app.api.kitsu import origin as kitsu_origin
from app.lib.simkl_credentials import SIMKL_V2_GRANT_FIELDS
from app.routes.auth.access import (
    CONFIGURE_STARTER,
    PROOF,
    SETTINGS_ATTEMPT,
    can_edit_settings,
    owning_user,
    session_uid,
    settings_target,
)
from app.services.db import db
from app.services.db.playback_grants import (
    AUTHORITY,
    TRACKER_FIELDS,
    account_lock,
    exact_user,
    identity_digest,
    owns_account,
    remember_tracker_authority,
)
from app.services.db.tokens import strike_fields
from app.services.db.users import insert_user, observed_user_fields, update_user_fields
from config import Config


def same_origin() -> bool:
    expected = kitsu_origin(f"{Config.PROTOCOL}://{request.host}")
    permitted = {kitsu_origin(f"{Config.PROTOCOL}://{host}") for host in (Config.REDIRECT_URL, *Config.ADDON_LEGACY_HOSTS)}
    supplied = request.headers.get("Origin")
    if supplied is None:
        supplied = request.headers.get("Referer", "")
    else:
        try:
            parts = urlsplit(supplied)
            if parts.path or parts.query or parts.fragment:
                return False
        except ValueError:
            return False
    return expected is not None and expected in permitted and kitsu_origin(supplied) == expected

_ATTEMPTS = "tracker_signin_attempts"
CLAIMS = "tracker_account_claims"
CLAIM_SESSION_KEY = "tracker_account_claim_id"
TRACKER_LABELS = {"mal": "MyAnimeList", "anilist": "AniList", "simkl": "Simkl"}
CLAIM_LABELS = {**TRACKER_LABELS, "kitsu": "Kitsu", "stremio": "Stremio", "nuvio": "Nuvio"}
_GRANT_FIELDS = {
    "mal": ("mal_access_token", "mal_refresh_token", "mal_expires_at", "mal_refresh_lock_owner"),
    "anilist": ("anilist_token",),
    "simkl": ("simkl_access_token", *SIMKL_V2_GRANT_FIELDS, "simkl_refresh_lock_owner"),
}
_MAX_ACCOUNTS = 20
_PREFIXES = {"anilist": "al_", "simkl": "simkl_"}


class TrackerSignInRequired(Exception):
    pass


class TrackerAccountConflict(Exception):
    pass


class TrackerLinkCollision(Exception):
    def __init__(self, other, current):
        self.other = other
        self.current = current


class TrackerAccountChoice(Exception):
    """A verified tracker that is on more than one AniSync account. The person picks the one that keeps it."""

    def __init__(self, accounts, guest_uid=None):
        self.uids = [str(account["uid"]) for account in accounts]
        self.guest_uid = guest_uid


def _drop_previous_claim(session_obj):
    if claim_id := session_obj.pop(CLAIM_SESSION_KEY, None):
        db.get_collection(CLAIMS).delete_one({"_id": claim_id, "binding": session_obj.get("tracker_attempt_binding")})


def store_signin_choice(session_obj, choice, provider, tracker_id, fields):
    now = datetime.now(UTC)
    claim_id = secrets.token_urlsafe(32)
    _drop_previous_claim(session_obj)
    # From here this browser can open the account, so it gets a new session ID, as after a finished sign-in.
    if hasattr(session_obj, "rotate"):
        session_obj.rotate()
    binding = session_obj["tracker_attempt_binding"] = secrets.token_urlsafe(24)
    db.get_collection(CLAIMS).insert_one({
        "_id": claim_id, "binding": binding, "provider": provider, "tracker_id": tracker_id, "fields": fields,
        "account_uids": choice.uids, "guest_uid": choice.guest_uid,
        "created_at": now, "expires_at": now + timedelta(minutes=10),
    })
    session_obj[CLAIM_SESSION_KEY] = claim_id


def store_tracker_claim(session_obj, collision, provider, tracker_id, fields):
    now = datetime.now(UTC)
    claim_id = secrets.token_urlsafe(32)
    _drop_previous_claim(session_obj)
    binding = session_obj.setdefault("tracker_attempt_binding", secrets.token_urlsafe(24))
    db.get_collection(CLAIMS).insert_one({
        "_id": claim_id, "binding": binding,
        "provider": provider, "tracker_id": tracker_id, "fields": fields,
        "old_uid": collision.other["uid"], "old_document": collision.other["_id"],
        "old_credentials": tracker_credentials_digest(provider, collision.other),
        "current_uid": collision.current["uid"], "current_document": collision.current["_id"],
        "created_at": now, "expires_at": now + timedelta(minutes=10),
    })
    session_obj[CLAIM_SESSION_KEY] = claim_id


def tracker_credentials_digest(provider, user):
    if provider == "kitsu":
        return identity_digest(user.get("kitsu_link_id") or "")
    if provider in ("stremio", "nuvio"):
        grant = db.get_collection(f"{provider}_user_grants").find_one({"_id": user["uid"]}, {"link_id": 1})
        return identity_digest((grant or {}).get("link_id") or "")
    return identity_digest(*(user.get(field) for field in _GRANT_FIELDS[provider] if field.endswith("_token")))


def clear_simkl_grant(user: dict) -> str | None:
    refresh = user.get("simkl_refresh_token")
    for field in (*SIMKL_V2_GRANT_FIELDS, "simkl_token_expired", "simkl_expired_at",
                  "simkl_refresh_lock_until", "simkl_refresh_lock_owner"):
        user.pop(field, None)
    return refresh


def apply_verified_tracker(user, provider, fields, *, preserve_preferences=False):
    """Apply the same verified provider fields in callbacks and in account choices."""
    was_guest = user.pop("is_guest", None)
    if not preserve_preferences:
        # New and former-guest accounts get tracker catalogs; an existing user's choice is kept.
        if was_guest or "enable_catalogs" not in user:
            user["enable_catalogs"] = True
        for field in ("enable_recommendations", "enable_discovery_catalogs", "show_filler_tags", "show_recap_tags",
                      "show_airing_in_synopsis", "show_tracking_in_synopsis"):
            user.setdefault(field, False)
        user.setdefault("sync_unlisted", True)
    enabled = f"{provider}_enabled"
    user[enabled] = bool(user.get(f"{provider}_token_expired")) or user.get(enabled, True)
    for field in (f"{provider}_token_expired", f"{provider}_expired_at", *strike_fields(provider)):
        user.pop(field, None)

    previous_refresh = None
    if provider == "mal":
        picture = fields.get("mal_picture") or user.get("anilist_picture", "")
    elif provider == "anilist":
        picture = fields.get("anilist_picture") or user.get("mal_picture") or user.get("picture") or ""
    else:
        picture = fields.get("simkl_avatar") or user.get("mal_picture") or user.get("anilist_picture") or user.get("picture") or ""
        previous_refresh = clear_simkl_grant(user)
    user.update(fields, picture=picture, last_profile_sync=datetime.now(UTC).replace(tzinfo=None))
    return previous_refresh


def start_tracker_attempt(session_obj, provider: str, intent: str, **fields) -> str:
    uid = None
    guest_uid = None
    if intent == "link":
        owner = owning_user(session_obj)
        if not owner:
            raise TrackerSignInRequired()
        uid = str(owner["uid"])
    elif intent == "settings":
        uid = settings_target(session_obj)
        if not uid:
            raise TrackerSignInRequired()
        intent = "signin"
    elif intent == "signin":
        current_uid = session_uid(session_obj)
        user = exact_user(current_uid) if current_uid else None
        if user and user.get("is_guest") and can_edit_settings(user, session_obj):
            guest_uid = current_uid
    else:
        raise TrackerSignInRequired()

    binding = session_obj.setdefault("tracker_attempt_binding", secrets.token_urlsafe(24))
    state = secrets.token_urlsafe(32)
    db.get_collection(_ATTEMPTS).insert_one({
        "_id": identity_digest(state), "provider": provider, "binding": binding, "intent": intent, "target_uid": uid,
        "guest_uid": guest_uid, "expires_at": datetime.now(UTC) + timedelta(minutes=10), **fields,
    })
    return state


def consume_tracker_attempt(session_obj, provider: str, state: str | None) -> dict | None:
    binding = session_obj.get("tracker_attempt_binding")
    if not state or len(state) > 80 or not binding:
        return None
    return db.get_collection(_ATTEMPTS).find_one_and_delete({
        "_id": identity_digest(state), "binding": binding, "provider": provider, "expires_at": {"$gt": datetime.now(UTC)},
    })


def save_tracker_connection(provider: str, original: dict, updated: dict) -> bool:
    if not original.get("uid"):
        return insert_user(updated)
    fields = {key: value for key, value in updated.items() if key not in original or original[key] != value}
    # A new, moved or removed login starts without rejections, even ones counted since `original` was read.
    strikes = strike_fields(provider)
    fields = {key: value for key, value in fields.items() if key not in strikes}
    removed = [*(original.keys() - updated.keys() - set(strikes)), *strikes]
    # The same for an expiry saved meanwhile: a late rejection of the old login must not switch off the new one.
    removed += [
        field for field in (f"{provider}_token_expired", f"{provider}_expired_at")
        if field not in updated and field not in removed
    ]
    expected = observed_user_fields(original, (TRACKER_FIELDS[provider][0], *_GRANT_FIELDS[provider]))
    if "_id" in original:
        expected["_id"] = original["_id"]
    if "picture" in fields or "picture" in removed:
        expected.update(observed_user_fields(original, ("picture",)))
    expired, enabled = f"{provider}_token_expired", f"{provider}_enabled"
    if updated.get(TRACKER_FIELDS[provider][1]) and enabled in updated and not original.get(expired):
        if update_user_fields(original["uid"], fields, removed, expected={**expected, expired: {"$ne": True}}):
            return True
        # Only if the old login just expired: that also switched the tracker off, so switch it back.
        fields[enabled] = updated[enabled]
        expected[expired] = True
    return update_user_fields(original["uid"], fields, removed, expected=expected)


def _identity_query(provider: str, tracker_id: str) -> dict:
    id_field, _ = TRACKER_FIELDS[provider]
    identifiers = [tracker_id]
    if tracker_id.isascii() and tracker_id.isdecimal() and len(tracker_id) < 19:
        identifiers.append(int(tracker_id))
    clauses = [{id_field: {"$in": identifiers}}]
    # Older disconnects could remove the provider field while leaving its trusted pin.
    pinned_uids = db.get_collection(AUTHORITY).distinct("_id", {f"ids.{provider}": {"$in": identifiers}})
    if pinned_uids:
        clauses.append({"uid": {"$in": pinned_uids}, id_field: {"$in": [None, ""]}})
    if provider in _PREFIXES:
        uid = f"{_PREFIXES[provider]}{tracker_id}"
        pins = (db.get_collection(AUTHORITY).find_one({"_id": uid}) or {}).get("ids") or {}
        # An old uid only counts while nothing newer pins the account to another tracker account.
        if str(pins.get(provider) or tracker_id) == tracker_id:
            clauses.append({"uid": uid, id_field: {"$in": [None, ""]}})
    return {"is_guest": {"$ne": True}, "$or": clauses}


def made_with(user: dict, provider: str) -> bool:
    """An account named after a tracker can always be opened with it, so that tracker can't leave it."""
    return provider in _PREFIXES and user["uid"].startswith(_PREFIXES[provider])


def _available_uid(users, tracker_id: str) -> str:
    from app.routes.auth.tracker_transfers import transfer_in_progress

    def available(uid):
        return not users.find_one({"uid": uid}) and not transfer_in_progress(uid)

    if tracker_id.isascii() and tracker_id.isdecimal() and len(tracker_id) <= 18 and available(tracker_id):
        return tracker_id
    while True:
        uid = str(100000000 + secrets.randbelow(900000000))
        if available(uid):
            return uid


@contextmanager
def resolve_or_create_user(session_obj, attempt: dict, provider: str, tracker_id: str):
    """Resolve a verified identity, save its fields, then establish the browser proof."""
    from app.routes.auth.tracker_transfers import tracker_identity_key, tracker_signin_lock, transfer_in_progress
    from app.services.db.playback_grants import LinkConflict

    if not tracker_id:
        raise TrackerAccountConflict()
    users = db.get_collection("users")
    target = attempt["target_uid"]
    linking = attempt["intent"] == "link"
    with tracker_signin_lock(tracker_identity_key(provider, tracker_id), account_lock):
        query = _identity_query(provider, tracker_id)
        if linking:
            if not target or session_uid(session_obj) != target:
                raise TrackerSignInRequired()
            uid = target
        else:
            matches = list(users.find(query).limit(_MAX_ACCOUNTS))
            if target and not any(match["uid"] == target for match in matches):
                raise TrackerAccountConflict()
            if len(matches) > 1:
                raise TrackerAccountChoice(matches, attempt.get("guest_uid"))
            matched = matches[0] if matches else None
            uid = str(matched["uid"]) if matched else _available_uid(users, tracker_id)

        with account_lock(uid):
            original = users.find_one({"uid": uid}) if linking else users.find_one({**query, "uid": uid})
            if linking and (
                not original or original.get("is_guest") or not owns_account(original, session_obj.get(PROOF))
            ):
                raise TrackerSignInRequired()
            if linking:
                if transfer_in_progress(uid):
                    raise LinkConflict()
                matches = list(users.find(query).limit(_MAX_ACCOUNTS))
                if len(matches) > 1:
                    if any(match["uid"] == uid for match in matches):
                        raise TrackerAccountChoice(matches)
                    raise TrackerAccountConflict()
                if matches and matches[0]["uid"] != uid:
                    raise TrackerLinkCollision(matches[0], original)
            if not linking and (target or matched) and not original:
                raise TrackerAccountConflict()

            user = (original or {}).copy()
            yield uid, user
            if not save_tracker_connection(provider, original or {}, user):
                raise TrackerAccountConflict()
            remember_tracker_authority(uid, user, trusted_link=(provider, tracker_id))

    guest_uid = attempt.get("guest_uid")
    if guest_uid and session_uid(session_obj) == guest_uid:
        # Delete only the temporary account that entered this verified sign-in.
        users.delete_one({"uid": guest_uid, "is_guest": True})
    finish_tracker_signin(session_obj, uid, provider, tracker_id, created=not original)


def forget_deleted_account(session_obj):
    """Start an empty session if this browser's account was just deleted, so the next message can be shown."""
    try:
        uid = session_uid(session_obj)
        if not uid or exact_user(uid):
            return
    except Exception:
        return
    session_obj.clear()
    if hasattr(session_obj, "rotate"):
        session_obj.rotate()


def finish_tracker_signin(session_obj, uid, provider, tracker_id, *, created=False):
    if hasattr(session_obj, "rotate"):
        session_obj.rotate()
    session_obj["user"] = {"uid": uid}
    session_obj[PROOF] = {"uid": uid, "provider": provider, "identity": tracker_id}
    session_obj.pop("install_link_csrf", None)
    session_obj.pop("rec_refresh_csrf", None)
    session_obj.pop(SETTINGS_ATTEMPT, None)
    session_obj.pop("tracker_attempt_binding", None)
    session_obj.pop(CLAIM_SESSION_KEY, None)
    if created:
        session_obj["is_new_user"] = True
        session_obj[CONFIGURE_STARTER] = str(uid)
    elif session_obj.get(CONFIGURE_STARTER) != uid:
        session_obj.pop(CONFIGURE_STARTER, None)
    if hasattr(session_obj, "permanent"):
        session_obj.permanent = True

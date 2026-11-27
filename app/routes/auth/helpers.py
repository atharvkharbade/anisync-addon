import secrets
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta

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
from app.services.db.users import insert_user, observed_user_fields, update_user_fields

_ATTEMPTS = "tracker_signin_attempts"
_GRANT_FIELDS = {
    "mal": ("mal_access_token", "mal_refresh_token", "mal_expires_at"),
    "anilist": ("anilist_token",),
    "simkl": ("simkl_access_token", "simkl_refresh_token", "simkl_expires_at", "simkl_token_version"),
}
_PREFIXES = {"anilist": "al_", "simkl": "simkl_"}


class TrackerSignInRequired(Exception):
    pass


class TrackerAccountConflict(Exception):
    pass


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
    removed = list(original.keys() - updated.keys())
    expected = observed_user_fields(original, (TRACKER_FIELDS[provider][0], *_GRANT_FIELDS[provider]))
    if "_id" in original:
        expected["_id"] = original["_id"]
    if "picture" in fields or "picture" in removed:
        expected.update(observed_user_fields(original, ("picture",)))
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
        clauses.append({"uid": f"{_PREFIXES[provider]}{tracker_id}", id_field: {"$in": [None, ""]}})
    return {"is_guest": {"$ne": True}, "$or": clauses}


def _available_uid(users, tracker_id: str) -> str:
    if tracker_id.isascii() and tracker_id.isdecimal() and len(tracker_id) <= 18 and not users.find_one({"uid": tracker_id}):
        return tracker_id
    while True:
        uid = str(100000000 + secrets.randbelow(900000000))
        if not users.find_one({"uid": uid}):
            return uid


@contextmanager
def resolve_or_create_user(session_obj, attempt: dict, provider: str, tracker_id: str):
    """Resolve a verified identity, save its fields, then establish the browser proof."""
    if not tracker_id:
        raise TrackerAccountConflict()
    users = db.get_collection("users")
    target = attempt["target_uid"]
    linking = attempt["intent"] == "link"
    query = _identity_query(provider, tracker_id)
    with account_lock(f"tracker:{identity_digest(provider, tracker_id)}"):
        if linking:
            if not target or session_uid(session_obj) != target:
                raise TrackerSignInRequired()
            if users.find_one({**query, "uid": {"$ne": target}}):
                raise TrackerAccountConflict()
            uid = target
        else:
            if target:
                matched = users.find_one({**query, "uid": target})
                if not matched:
                    raise TrackerAccountConflict()
            else:
                matches = list(users.find(query).limit(2))
                if len(matches) > 1:
                    raise TrackerAccountConflict()
                matched = matches[0] if matches else None
            uid = str(matched["uid"]) if matched else _available_uid(users, tracker_id)

        with account_lock(uid):
            original = users.find_one({"uid": uid}) if linking else users.find_one({**query, "uid": uid})
            if linking and (
                not original or original.get("is_guest") or not owns_account(original, session_obj.get(PROOF))
            ):
                raise TrackerSignInRequired()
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
    if hasattr(session_obj, "rotate"):
        session_obj.rotate()
    session_obj["user"] = {"uid": uid}
    session_obj[PROOF] = {"uid": uid, "provider": provider, "identity": tracker_id}
    session_obj.pop("install_link_csrf", None)
    session_obj.pop(SETTINGS_ATTEMPT, None)
    session_obj.pop("tracker_attempt_binding", None)
    if not original:
        session_obj["is_new_user"] = True
        session_obj[CONFIGURE_STARTER] = str(uid)
    if hasattr(session_obj, "permanent"):
        session_obj.permanent = True

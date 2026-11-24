import secrets

from app.services.db import db, get_user
from app.services.db.playback_grants import owns_account, remember_tracker_authority

_LOGIN_PROVIDERS = {
    "find_user_by_mal_id": "mal",
    "find_user_by_anilist_id": "anilist",
    "find_user_by_simkl_id": "simkl",
}


def resolve_or_create_user(session_obj, tracker_id: str, find_by_tracker_func) -> tuple[str, dict]:
    """Resolves an existing user or creates a new UID for an authenticated tracker account.

    Handles:
    - Preserving existing authenticated user session if present (account linking)
    - Deleting temporary guest user record if user was in guest mode
    - Finding user by tracker ID in the database
    - Generating a unique 9-digit UID if no clean UID exists
    - Setting the session user cookie
    """
    user_session = session_obj.get("user")
    old_guest_uid = None
    provider = _LOGIN_PROVIDERS.get(getattr(find_by_tracker_func, "__name__", ""))

    if user_session and user_session.get("uid") and not user_session["uid"].startswith("guest_"):
        uid = user_session["uid"]
        user = get_user(uid) or {}
        if provider and user:
            if owns_account(user, session_obj.get("playback_auth")):
                remember_tracker_authority(uid, user, trusted_link=(provider, tracker_id))
            else:
                remember_tracker_authority(uid, user)
    else:
        if user_session and user_session.get("uid", "").startswith("guest_"):
            old_guest_uid = user_session["uid"]

        user = find_by_tracker_func(tracker_id) or {}
        uid = user.get("uid")

        is_new_account = not bool(uid)
        if not uid:
            if tracker_id.isdigit() and not db.get_collection("users").find_one({"uid": tracker_id}):
                uid = tracker_id
            else:
                while True:
                    candidate = str(100000000 + secrets.randbelow(900000000))
                    if not db.get_collection("users").find_one({"uid": candidate}):
                        uid = candidate
                        break

        if old_guest_uid:
            db.get_collection("users").delete_one({"_id": old_guest_uid})
            db.get_collection("users").delete_one({"uid": old_guest_uid})

        if hasattr(session_obj, "rotate"):
            session_obj.rotate()

        session_obj["user"] = {"uid": uid}
        session_obj.pop("playback_auth", None)
        if provider:
            if is_new_account:
                remember_tracker_authority(uid, user, first=(provider, tracker_id))
            else:
                remember_tracker_authority(uid, user)
            session_obj["playback_auth"] = {"uid": uid, "provider": provider, "identity": tracker_id}
        if is_new_account:
            session_obj["is_new_user"] = True
            user.setdefault("sync_unlisted", True)
            user.setdefault("show_filler_tags", False)
            user.setdefault("show_airing_in_synopsis", False)
            user.setdefault("show_tracking_in_synopsis", False)
            user.setdefault("enable_discovery_catalogs", False)
            user.setdefault("enable_recommendations", False)
        if hasattr(session_obj, "permanent"):
            session_obj.permanent = True

    return uid, user

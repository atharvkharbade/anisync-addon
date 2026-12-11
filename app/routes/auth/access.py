"""Authorization shared by the settings page and account integrations."""
from datetime import UTC, datetime, timedelta

from app.services.db.playback_grants import exact_user, fallback_proof, identity_digest, owns_account

SETTINGS_ATTEMPT = "settings_signin"
CONFIGURE_STARTER = "configure_starter_uid"
PROOF = "playback_auth"


def session_uid(session_obj) -> str | None:
    uid = (session_obj.get("user") or {}).get("uid")
    return str(uid) if uid else None


def owning_user(session_obj) -> dict | None:
    uid = session_uid(session_obj)
    user = exact_user(uid) if uid else None
    if user and not user.get("is_guest") and owns_account(user, session_obj.get(PROOF)):
        return user
    return None


def guest_settings_proof(user: dict) -> dict:
    return {
        "uid": str(user["uid"]), "provider": "guest_settings",
        "identity": identity_digest(user["manifest_token"]),
    }


def can_edit_settings(user: dict, session_obj) -> bool:
    if session_uid(session_obj) != str(user["uid"]):
        return False
    proof = session_obj.get(PROOF)
    if user.get("is_guest"):
        return bool(user.get("manifest_token") and proof == guest_settings_proof(user))
    return owns_account(user, proof)


def remember_settings_target(session_obj, uid: str) -> None:
    session_obj[SETTINGS_ATTEMPT] = {"uid": uid, "expires": (datetime.now(UTC) + timedelta(minutes=10)).timestamp()}


def settings_target(session_obj) -> str | None:
    target = session_obj.get(SETTINGS_ATTEMPT)
    if target and target["expires"] > datetime.now(UTC).timestamp():
        return target["uid"]
    return None


def refresh_proof_after_disconnect(session_obj, user: dict | None) -> None:
    """Keep PROOF valid via another remaining provider when one is disconnected."""
    try:
        if isinstance(user, dict) and owns_account(user, session_obj.get(PROOF)):
            return
        replacement = fallback_proof(user) if isinstance(user, dict) else None
    except Exception:
        replacement = None
    if replacement:
        session_obj[PROOF] = replacement
    else:
        session_obj.pop(PROOF, None)

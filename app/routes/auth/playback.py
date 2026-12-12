"""Session and request checks shared by the playback integrations."""
from hashlib import sha256
from hmac import new as hmac_digest
from urllib.parse import urlsplit

from quart import request, session, url_for

from app.api.kitsu import origin
from app.lib.log import get_logger
from app.routes.auth.access import (
    CONFIGURE_STARTER,
    PROOF,
    SETTINGS_ATTEMPT,
    refresh_proof_after_disconnect,
    session_uid,
    settings_target,
)
from app.routes.auth.kitsu import _consume_attempt
from app.routes.utils import get_remote_ip
from app.services.db.kitsu_grants import get_kitsu_grant
from app.services.db.playback_grants import TRACKER_FIELDS, LinkConflict, db, exact_user, grants, has_login, owns_account, transfer_in_progress
from config import Config

logger = get_logger("auth")
FAILURE = "Sign-in or connection failed. Check your credentials and try again."


def response(status: int = 200, **data):
    return (data if status < 400 else {"ok": False, "error": FAILURE}), status, {"Cache-Control": "no-store"}


def _same_origin() -> bool:
    expected = origin(f"{Config.PROTOCOL}://{request.host}")
    permitted = {origin(f"{Config.PROTOCOL}://{host}") for host in (Config.REDIRECT_URL, *Config.ADDON_LEGACY_HOSTS)}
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
    return expected is not None and expected in permitted and origin(supplied) == expected


async def payload() -> dict:
    if not _same_origin():
        raise PermissionError()
    if not request.is_json or (request.content_length or 0) > 32768:
        raise ValueError()
    data = await request.get_json(silent=True)
    if not isinstance(data, dict):
        raise ValueError()
    return data


def field(data: dict, name: str, limit: int, *, required: bool = True) -> str:
    value = data.get(name, "")
    if not isinstance(value, str) or len(value) > limit or (required and not value.strip()):
        raise ValueError()
    return value


def limit_attempt(provider: str, bucket: str | None = None, *, ip: bool = True) -> bool:
    collection = db.get_collection("playback_login_limits")
    if ip and not _consume_attempt(collection, f"{provider}:ip:{get_remote_ip()}"):
        return False
    if bucket is None:
        return True
    digest = hmac_digest(Config.SECRET_KEY.encode(), bucket.encode(), sha256).hexdigest()
    return _consume_attempt(collection, f"{provider}:identity:{digest}")


def target_uid(*, signin: bool = False) -> str | None:
    if signin:
        return None
    uid = session_uid(session)
    user = exact_user(uid) if uid else None
    if not user or user.get("is_guest"):
        return None
    if not owns_account(user, session.get(PROOF)):
        raise PermissionError()
    return uid


def connection_target(data: dict) -> tuple[str | None, str | None]:
    intent = data.get("intent")
    if intent == "settings":
        uid = settings_target(session)
        if not uid:
            raise PermissionError()
        return None, uid
    if intent not in (None, "signin"):
        raise ValueError()
    return target_uid(signin=intent == "signin"), None


def finish_signin(provider: str, identity: str, uid: str, created: bool, enabled: bool) -> None:
    keep_existing = False
    if enabled and not created:
        existing = session.get(PROOF)
        if isinstance(existing, dict) and existing.get("uid") == uid:
            try:
                current_user = exact_user(uid)
                keep_existing = bool(current_user and owns_account(current_user, existing))
            except Exception:
                keep_existing = False
    if hasattr(session, "rotate"):
        session.rotate()
    session["user"] = {"uid": uid}
    if enabled and not keep_existing:
        session[PROOF] = {"uid": uid, "provider": provider, "identity": identity}
    session.pop("install_link_csrf", None)
    session.pop(SETTINGS_ATTEMPT, None)
    session.pop("tracker_attempt_binding", None)
    session.pop("tracker_account_claim_id", None)
    session.pop(CONFIGURE_STARTER, None)
    if created:
        session["is_new_user"] = True
        session[CONFIGURE_STARTER] = uid
    if hasattr(session, "permanent"):
        session.permanent = True


def after_disconnect(uid: str) -> bool:
    user = exact_user(uid) or {}
    still_connected = bool(
        user and not user.get("is_guest") and (
            any(user.get(token) for _, token in TRACKER_FIELDS.values())
            or has_login(uid)
            or bool(get_kitsu_grant(user, {"_id": 1}))
        )
    )
    if still_connected:
        refresh_proof_after_disconnect(session, user)
        return True
    session.pop(PROOF, None)
    session.pop("user", None)
    if hasattr(session, "rotate"):
        session.rotate()
    return False


def refresh_recommendations(uid: str) -> None:
    from app.services.recommendations.cache import trigger_recommendation_update_background

    try:
        trigger_recommendation_update_background(uid, force=True)
    except Exception as error:
        logger.warning("Playback recommendation rebuild could not be scheduled: %s", type(error).__name__)


def maybe_playback_claim(provider: str, identity: str, fields: dict, target: str | None, signin_uid: str | None) -> str | None:
    if not target or signin_uid:
        return None
    owned = grants(provider).find_one({"identity": identity}, {"_id": 1, "login_enabled": 1})
    if not owned or owned["_id"] == target or not owned.get("login_enabled"):
        return None
    other = exact_user(owned["_id"])
    current = exact_user(target)
    if (
        not other or not current or other.get("is_guest") or current.get("is_guest")
        or transfer_in_progress(target, owned["_id"])
    ):
        return None
    from app.routes.auth.helpers import TrackerLinkCollision, store_tracker_claim
    store_tracker_claim(session, TrackerLinkCollision(other, current), provider, identity, fields)
    return url_for("ui.configure", _anchor="accounts")


def connect_error(error: Exception):
    if isinstance(error, PermissionError):
        return response(403)
    if isinstance(error, LinkConflict):
        return response(409)
    logger.info("Playback connection failed: %s", type(error).__name__)
    return response(400)

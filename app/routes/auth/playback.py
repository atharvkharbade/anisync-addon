"""Session and request checks shared by the playback integrations."""
from hashlib import sha256
from hmac import new as hmac_digest
from urllib.parse import urlsplit

from quart import request, session

from app.api.kitsu import origin
from app.lib.log import get_logger
from app.routes.auth.kitsu import _consume_attempt
from app.routes.utils import get_remote_ip
from app.services.db.playback_grants import TRACKER_FIELDS, LinkConflict, db, exact_user, has_login
from config import Config

logger = get_logger("auth")
PROOF = "playback_auth"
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


def target_uid() -> str | None:
    uid = (session.get("user") or {}).get("uid")
    if not uid or str(uid).startswith("guest_"):
        return None
    user = exact_user(uid)
    if not user:
        raise LinkConflict()
    return None if user.get("is_guest") else str(uid)


def finish_signin(provider: str, identity: str, uid: str, created: bool, enabled: bool) -> None:
    previous_uid = (session.get("user") or {}).get("uid")
    if hasattr(session, "rotate"):
        session.rotate()
    session["user"] = {"uid": uid}
    # A same-user integration-only connect preserves the configure session's existing authority.
    if enabled:
        session[PROOF] = {"uid": uid, "provider": provider, "identity": identity}
    elif previous_uid != uid or not session.get(PROOF):
        session[PROOF] = {"uid": uid, "provider": "manifest"}
    if created:
        session["is_new_user"] = True
    if hasattr(session, "permanent"):
        session.permanent = True


def after_disconnect(uid: str) -> bool:
    user = exact_user(uid) or {}
    still_connected = any(user.get(token) for _, token in TRACKER_FIELDS.values()) or has_login(uid)
    if not still_connected:
        session.pop(PROOF, None)
        session.pop("user", None)
        if hasattr(session, "rotate"):
            session.rotate()
    return still_connected


def refresh_recommendations(uid: str) -> None:
    from app.services.recommendations.cache import trigger_recommendation_update_background

    try:
        trigger_recommendation_update_background(uid, force=True)
    except Exception as error:
        logger.warning("Playback recommendation rebuild could not be scheduled: %s", type(error).__name__)


def connect_error(error: Exception):
    if isinstance(error, PermissionError):
        return response(403)
    if isinstance(error, LinkConflict):
        return response(409)
    logger.info("Playback connection failed: %s", type(error).__name__)
    return response(400)

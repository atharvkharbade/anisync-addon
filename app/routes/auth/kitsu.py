from datetime import UTC, datetime, timedelta
from hashlib import sha256

import httpx
from pymongo.errors import DuplicateKeyError
from quart import flash, redirect, request, session, url_for

from app.api import kitsu as kitsu_api
from app.lib.log import get_logger
from app.routes.auth.access import PROOF, owning_user, refresh_proof_after_disconnect, settings_target
from app.routes.auth.helpers import same_origin as _same_origin
from app.routes.utils import get_remote_ip
from app.services.db.kitsu_grants import (
    KITSU_USER_FIELDS,
    get_kitsu_grant,
    grants,
    invalidate_kitsu_cache,
    link_kitsu,
    unlink_kitsu,
)
from app.services.db.playback_grants import LinkConflict, has_login
from app.services.kitsu_auth import get_service_kitsu_user_id

from .blueprint import auth_bp

logger = get_logger("auth")
SIGN_IN_FAILED = "Kitsu sign-in failed. Check your email and password."
LINKED_ELSEWHERE = (
    "This Kitsu account is already connected to another AniSync account. "
    "Sign in with Kitsu to open those settings, or disconnect Kitsu there first."
)
KITSU_UNAVAILABLE = "Kitsu didn't respond. Try again in a minute."
KITSU_SERVICE_ACCOUNT = "This Kitsu account is reserved for the server and cannot be linked."


def _is_kitsu_upstream_error(error: Exception) -> bool:
    if isinstance(error, (TimeoutError, httpx.TimeoutException, httpx.RequestError)):
        return True
    if isinstance(error, kitsu_api.KitsuOAuthError):
        return error.code == "transport" or (
            error.status is not None and (error.status >= 500 or error.status == 429)
        )
    if isinstance(error, kitsu_api.KitsuAPIError):
        return error.status is None or error.status >= 500 or error.status == 429
    return False


def _consume_attempt(collection, key: str) -> bool:
    now = datetime.now(UTC).replace(tzinfo=None, microsecond=0)
    cutoff = now - timedelta(minutes=1)
    for _ in range(6):
        existing = collection.find_one({"_id": key})
        previous = existing["attempts"] if existing else []
        active = [ts for ts in previous if ts > cutoff]
        if len(active) >= 5:
            return False
        fields = {"attempts": [*active, now], "expires_at": now + timedelta(minutes=1)}
        if existing:
            if collection.update_one({"_id": key, "attempts": previous}, {"$set": fields}).matched_count:
                return True
        else:
            try:
                collection.insert_one({"_id": key, **fields})
                return True
            except DuplicateKeyError:
                continue
    return False


def _allowed_attempt(username: str) -> bool:
    from app.services.db import db

    collection = db.get_collection("kitsu_login_limits")
    digest = sha256(username.strip().lower().encode()).hexdigest()
    return _consume_attempt(collection, f"ip:{get_remote_ip()}") and _consume_attempt(collection, f"login:{digest}")


def _session_user() -> dict | None:
    return owning_user(session)


def _kitsu_owners(kitsu_user_id: str, *, excluding: str | None = None) -> list[str]:
    from app.services.db import db

    query = {"kitsu_user_id": kitsu_user_id, "is_guest": {"$ne": True}}
    if excluding:
        query["uid"] = {"$ne": excluding}
    return [str(doc["uid"]) for doc in db.get_collection("users").find(query, {"uid": 1}).limit(2)]


async def _connect_response(ok: bool, status: int, error: str = SIGN_IN_FAILED):
    if request.is_json:
        payload = {"ok": ok} if ok else {"ok": False, "error": error}
        return payload, status, {"Cache-Control": "no-store"}
    await flash("Connected to Kitsu." if ok else error, "success" if ok else "danger")
    response = redirect(url_for("ui.configure", _anchor="accounts"), code=303)
    response.headers["Cache-Control"] = "no-store"
    return response


@auth_bp.post("/connect-kitsu")
async def connect_kitsu():
    if not _same_origin():
        return {"ok": False, "error": SIGN_IN_FAILED}, 403
    try:
        user = _session_user()
        if not user:
            return {"ok": False, "error": SIGN_IN_FAILED}, 403
        if request.content_length is not None and request.content_length > 16_384:
            return {"ok": False, "error": SIGN_IN_FAILED}, 413
        data = await request.get_json(silent=True) if request.is_json else await request.form
        username = data.get("username") if hasattr(data, "get") else None
        password = data.get("password") if hasattr(data, "get") else None
        if not isinstance(username, str) or not username.strip() or len(username) > 320:
            return await _connect_response(False, 400)
        if not isinstance(password, str) or not password or len(password) > 4096:
            return await _connect_response(False, 400)
        if not _allowed_attempt(username):
            return {"ok": False, "error": SIGN_IN_FAILED}, 429
        previous = get_kitsu_grant(user)
        try:
            token_data = await kitsu_api.password_login(username.strip(), password)
        finally:
            del password, data
        fields = kitsu_api.grant_fields(token_data)
        profile = await kitsu_api.get_self(fields["access_token"])
        service_id = await get_service_kitsu_user_id()
        if service_id and str(profile["id"]) == service_id:
            logger.warning("Kitsu connect refused: matches server service account")
            return await _connect_response(False, 403, KITSU_SERVICE_ACCOUNT)
        from app.routes.auth.helpers import TrackerLinkCollision, store_tracker_claim
        from app.routes.auth.tracker_transfers import tracker_identity_key
        from app.services.db.playback_grants import account_lock, exact_user, transfer_in_progress

        # Serialized per Kitsu identity with sign-in and transfers, so two flows can't claim it at once.
        with account_lock(tracker_identity_key("kitsu", str(profile["id"]))):
            owners = _kitsu_owners(str(profile["id"]), excluding=str(user["uid"]))
            if owners:
                other = exact_user(owners[0]) if len(owners) == 1 else None
                if (
                    other and not other.get("is_guest")
                    and not transfer_in_progress(str(user["uid"]), str(other["uid"]))
                ):
                    store_tracker_claim(
                        session, TrackerLinkCollision(other, user), "kitsu", str(profile["id"]),
                        {"profile": profile, "fields": fields},
                    )
                    if request.is_json:
                        return {
                            "ok": False, "error": LINKED_ELSEWHERE,
                            "claim_url": url_for("ui.configure", _anchor="accounts"),
                        }, 409, {"Cache-Control": "no-store"}
                    return redirect(url_for("ui.configure", _anchor="accounts"), code=303)
                # One Kitsu identity belongs to one AniSync account, so Kitsu sign-in stays unambiguous.
                return await _connect_response(False, 409, LINKED_ELSEWHERE)
            current = _session_user()
            if not current or current["uid"] != user["uid"] or not link_kitsu(current, profile, fields, previous):
                return await _connect_response(False, 409)
        if previous:
            invalidate_kitsu_cache(str(user["uid"]), previous["link_id"])
    except LinkConflict:
        logger.info("Kitsu sign-in conflict: LinkConflict")
        return await _connect_response(False, 409, "Try again in a moment.")
    except Exception as error:
        logger.info("Kitsu sign-in failed: %s", type(error).__name__)
        if _is_kitsu_upstream_error(error):
            return await _connect_response(False, 503, KITSU_UNAVAILABLE)
        return await _connect_response(False, 400)
    return await _connect_response(True, 200)


@auth_bp.post("/signin-kitsu")
async def signin_kitsu():
    if not _same_origin():
        return {"ok": False, "error": SIGN_IN_FAILED}, 403
    try:
        if request.content_length is not None and request.content_length > 16_384:
            return {"ok": False, "error": SIGN_IN_FAILED}, 413
        data = await request.get_json(silent=True) if request.is_json else await request.form
        username = data.get("username") if hasattr(data, "get") else None
        password = data.get("password") if hasattr(data, "get") else None
        intent = data.get("intent") if hasattr(data, "get") else None
        if intent not in (None, "signin", "settings"):
            return await _connect_response(False, 400)
        target = settings_target(session) if intent == "settings" else None
        if intent == "settings" and not target:
            return await _connect_response(False, 403)
        if not isinstance(username, str) or not username.strip() or len(username) > 320:
            return await _connect_response(False, 400)
        if not isinstance(password, str) or not password or len(password) > 4096:
            return await _connect_response(False, 400)
        if not _allowed_attempt(username):
            return {"ok": False, "error": SIGN_IN_FAILED}, 429

        try:
            token_data = await kitsu_api.password_login(username.strip(), password)
        finally:
            del password, data

        fields = kitsu_api.grant_fields(token_data)
        profile = await kitsu_api.get_self(fields["access_token"])
        kitsu_user_id = str(profile["id"])
        service_id = await get_service_kitsu_user_id()
        if service_id and kitsu_user_id == service_id:
            logger.warning("Kitsu sign-in refused: matches server service account")
            return await _connect_response(False, 403, KITSU_SERVICE_ACCOUNT)

        import secrets
        from app.routes.auth.helpers import finish_tracker_signin
        from app.routes.auth.tracker_transfers import tracker_identity_key
        from app.services.db import db
        from app.services.db.kitsu_grants import KITSU_CATALOGS, token_fields
        from app.services.db.playback_grants import account_lock, remember_tracker_authority

        # Serialized per Kitsu identity with /connect-kitsu and transfers.
        with account_lock(tracker_identity_key("kitsu", kitsu_user_id)):
            users_col = db.get_collection("users")
            query = {"kitsu_user_id": kitsu_user_id, "is_guest": {"$ne": True}}
            if target:
                query["uid"] = target
            elif len(_kitsu_owners(kitsu_user_id)) > 1:
                logger.warning("Kitsu sign-in refused: identity is linked to more than one account")
                return await _connect_response(False, 409, LINKED_ELSEWHERE)
            matched = users_col.find_one(query)
            if target and (not matched or settings_target(session) != target):
                return await _connect_response(False, 403)
            is_new = matched is None

            if matched:
                user = matched
                uid = str(user["uid"])
                previous = get_kitsu_grant(user)
                if not link_kitsu(user, profile, fields, previous):
                    return await _connect_response(False, 409)
                if previous:
                    invalidate_kitsu_cache(uid, previous["link_id"])
            else:
                while True:
                    uid = str(100000000 + secrets.randbelow(900000000))
                    if not users_col.find_one({"uid": uid}):
                        break

                link_id = secrets.token_hex(16)
                user = {
                    "uid": uid,
                    "manifest_token": secrets.token_urlsafe(24),
                    "allow_legacy_uid": False,
                    "created_at": datetime.now(UTC).replace(tzinfo=None),
                    "enable_catalogs": True,
                    "enable_recommendations": False,
                    "enable_discovery_catalogs": False,
                    "sync_unlisted": True,
                    "tracking_events_enabled": True,
                    "tracking_events_revision": secrets.token_hex(12),
                    "title_language": "english",
                    "metadata_language": "eng",
                    "metadata_provider": "kitsu",
                    "meta_synopsis_provider": "kitsu",
                    "meta_episodes_provider": "anizp",
                    "meta_poster_provider": "auto",
                    "meta_backdrop_provider": "auto",
                    "meta_artwork_provider": "anilist",
                    "meta_airing_provider": "anilist",
                    # No saved "catalogs" list: like other new accounts, the default rows (Kitsu lists
                    # included) apply until the user saves a lineup.
                    "catalogs_order": [*KITSU_CATALOGS],
                    "kitsu_user_id": kitsu_user_id,
                    "kitsu_username": profile.get("username", ""),
                    "kitsu_avatar": profile.get("avatar", ""),
                    "kitsu_link_id": link_id,
                    "kitsu_enabled": True,
                    "kitsu_sync_progress": True,
                }
                users_col.insert_one(user)
                grants().insert_one({
                    "_id": uid,
                    "link_id": link_id,
                    **token_fields(fields),
                })

        finish_tracker_signin(session, uid, "kitsu", kitsu_user_id, created=is_new)
        remember_tracker_authority(uid, user, trusted_link=("kitsu", kitsu_user_id))

    except LinkConflict:
        logger.info("Kitsu signin conflict: LinkConflict")
        return await _connect_response(False, 409, "Try again in a moment.")
    except Exception as error:
        logger.info("Kitsu signin failed: %s", type(error).__name__)
        if _is_kitsu_upstream_error(error):
            return await _connect_response(False, 503, KITSU_UNAVAILABLE)
        return await _connect_response(False, 400)

    return await _connect_response(True, 200)


@auth_bp.post("/disconnect-kitsu")
async def disconnect_kitsu():
    if not _same_origin():
        return "Forbidden", 403
    try:
        user = _session_user()
        if not user:
            return "Forbidden", 403
        # Kitsu reuses one OAuth token across all logins of an account, so only delete our copy.
        unlinked, _removed = unlink_kitsu(user)
        if user.get("kitsu_link_id"):
            invalidate_kitsu_cache(str(user["uid"]), user["kitsu_link_id"])
    except Exception as error:
        logger.warning("Kitsu unlink failed: %s", type(error).__name__)
        unlinked = False

    if not unlinked:
        await flash("Failed to disconnect from Kitsu. Please try again.", "danger")
        return redirect(url_for("ui.configure", _anchor="accounts"), code=303)
    await flash("Disconnected from Kitsu.", "info")
    if any(user.get(field) for field in ("mal_access_token", "anilist_token", "simkl_access_token")) or has_login(user["uid"]):
        remaining_user = {k: v for k, v in user.items() if k not in KITSU_USER_FIELDS}
        refresh_proof_after_disconnect(session, remaining_user)
        return redirect(url_for("ui.configure", _anchor="accounts"), code=303)
    session.pop(PROOF, None)
    session.pop("user", None)
    return redirect(url_for("ui.index"), code=303)

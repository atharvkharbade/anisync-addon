from datetime import datetime

import httpx
from quart import flash, redirect, render_template, request, session, url_for

from app.api import anilist as al_api
from app.lib.log import get_logger
from app.lib.notices import SIGN_IN_TO_LINK, TRACKER_ACCOUNT_CONFLICT
from app.routes.auth.access import owning_user
from app.routes.auth.blueprint import auth_bp
from app.routes.auth.helpers import (
    TrackerAccountConflict,
    TrackerSignInRequired,
    consume_tracker_attempt,
    resolve_or_create_user,
    save_tracker_connection,
    start_tracker_attempt,
)
from app.routes.utils import rate_limit
from app.services.db import invalidate_user_watchlist_cache
from app.services.db.kitsu_grants import get_kitsu_grant
from app.services.db.playback_grants import has_login
from config import Config

logger = get_logger("auth")


@auth_bp.route("/authorize-anilist")
@rate_limit(limit=10, period_seconds=60)
async def authorize_anilist():
    try:
        state = start_tracker_attempt(session, "anilist", request.args.get("intent", "signin"))
    except TrackerSignInRequired:
        await flash(SIGN_IN_TO_LINK, "warning")
        return redirect(url_for("ui.configure"))
    anilist_url = (
        f"https://anilist.co/api/v2/oauth/authorize"
        f"?client_id={Config.ANILIST_CLIENT_ID}"
        f"&response_type=token"
        f"&state={state}"
    )
    return redirect(anilist_url)


@auth_bp.route("/anilist-callback")
@rate_limit(limit=10, period_seconds=60)
async def anilist_callback():
    return await render_template("anilist_callback.html"), 200, {
        "Cache-Control": "no-store", "Referrer-Policy": "no-referrer",
    }


@auth_bp.route("/anilist-save", methods=["POST"])
@rate_limit(limit=10, period_seconds=60)
async def anilist_save():
    form = await request.form
    token = form.get("token", "").strip()
    req_state = form.get("state", "").strip()
    attempt = consume_tracker_attempt(session, "anilist", req_state)
    if not attempt:
        return {"ok": False, "error": "Invalid OAuth state (CSRF check failed)"}, 403

    if not token:
        return {"ok": False, "error": "No token provided"}, 400

    try:
        viewer = await al_api.get_viewer(token)
        anilist_uid = str(viewer.get("id") or "")
        anilist_username = viewer.get("name", "")
        anilist_picture = viewer.get("avatar", {}).get("large", "")

        with resolve_or_create_user(session, attempt, "anilist", anilist_uid) as (uid, user):
            user.pop("is_guest", None)
            user["enable_catalogs"] = True
            user.setdefault("enable_recommendations", False)
            user.setdefault("enable_discovery_catalogs", False)
            user.setdefault("sync_unlisted", True)
            user.setdefault("show_filler_tags", False)
            user.setdefault("show_airing_in_synopsis", False)
            user.setdefault("show_tracking_in_synopsis", False)

            user.update(
                {
                    "uid": uid,
                    "anilist_id": anilist_uid,
                    "anilist_token": token,
                    "anilist_username": anilist_username,
                    "anilist_enabled": True if user.get("anilist_token_expired") else user.get("anilist_enabled", True),
                    "anilist_picture": anilist_picture,
                    "picture": anilist_picture or user.get("mal_picture") or user.get("picture") or "",
                    "last_profile_sync": datetime.utcnow(),
                    "anilist_consecutive_auth_errors": 0,
                }
            )
            user.pop("anilist_last_auth_error_at", None)
            user.pop("anilist_token_expired", None)
            user.pop("anilist_expired_at", None)
        invalidate_user_watchlist_cache(uid)
        return {"ok": True, "username": anilist_username}

    except TrackerSignInRequired:
        return {"ok": False, "error": SIGN_IN_TO_LINK}, 403
    except TrackerAccountConflict:
        return {"ok": False, "error": TRACKER_ACCOUNT_CONFLICT}, 409

    # Order matters: AnilistTokenInvalidError is a custom Exception, caught first before httpx errors
    except al_api.AnilistTokenInvalidError:
        logger.error("AniList rejected the token")
        return {"ok": False, "error": "Your AniList session token is invalid or expired. Please authorize again."}, 401

    # TimeoutException is a subclass of RequestError; must be caught before generic RequestError
    except (TimeoutError, httpx.TimeoutException) as e:
        logger.error("AniList authorization failed: %s", type(e).__name__)
        return {"ok": False, "error": "Connection to AniList timed out. Please try again."}, 504

    # ConnectError is a subclass of RequestError; must be caught before generic RequestError
    except httpx.ConnectError as e:
        logger.error("AniList authorization failed: %s", type(e).__name__)
        return {"ok": False, "error": "Unable to connect to AniList. Connection or DNS lookup failed."}, 502

    except httpx.HTTPStatusError as e:
        status = e.response.status_code
        logger.error("AniList authorization failed: HTTP %d", status)
        if status == 429:
            return {"ok": False, "error": "AniList rate limit reached. Please wait a moment and try again."}, 429
        if status in (401, 403):
            return {"ok": False, "error": "AniList rejected the token (it may have expired or been revoked). Please authorize again."}, 401
        if 500 <= status <= 599:
            return {"ok": False, "error": f"AniList service is temporarily unavailable (HTTP {status}). Please try again later."}, 502
        return {"ok": False, "error": f"AniList error: HTTP {status}. Please try again."}, 502

    # Catches all remaining transport / protocol RequestErrors
    except httpx.RequestError as e:
        logger.error("AniList authorization failed: %s", type(e).__name__)
        return {"ok": False, "error": "Unable to communicate with AniList. Network or proxy connection error."}, 502

    # Fallback for unexpected internal errors
    except Exception as e:
        logger.error("AniList authorization failed: %s", type(e).__name__)
        return {"ok": False, "error": "Failed to complete AniList authorization. Please try again."}, 500


@auth_bp.route("/disconnect-anilist", methods=["GET", "POST"])
@rate_limit(limit=10, period_seconds=60)
async def disconnect_anilist():
    user = owning_user(session)
    if not user:
        return redirect(url_for("ui.index"))

    if request.method == "GET" and request.args.get("confirm") != "1":
        await flash("Confirmation required to disconnect tracker.", "warning")
        return redirect(url_for("ui.configure"))

    if user:
        original = user.copy()
        user.pop("anilist_token", None)
        user.pop("anilist_username", None)
        user.pop("anilist_picture", None)
        user.pop("anilist_token_expired", None)
        user.pop("anilist_expired_at", None)

        kitsu_linked = get_kitsu_grant(user, {"_id": 1}) is not None
        still_connected = user.get("mal_access_token") or user.get("simkl_access_token") or kitsu_linked or has_login(user["uid"])
        if still_connected:
            user["picture"] = user.get("mal_picture") or user.get("simkl_avatar") or (user.get("kitsu_avatar") if kitsu_linked else "") or ""
        else:
            user.pop("picture", None)

        if not save_tracker_connection("anilist", original, user):
            await flash("Failed to disconnect from AniList.", "danger")
            return redirect(url_for("ui.configure"))
        invalidate_user_watchlist_cache(user["uid"])
        if still_connected:
            await flash("Disconnected from AniList.", "info")
            return redirect(url_for("ui.configure"))
        session.pop("user", None)
        session.pop("playback_auth", None)
        await flash("Disconnected from AniList and logged out.", "info")
    return redirect(url_for("ui.index"))

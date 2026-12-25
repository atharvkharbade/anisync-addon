import httpx
from quart import flash, redirect, render_template, request, session, url_for

from app.api import anilist as al_api
from app.lib.log import get_logger
from app.lib.notices import SIGN_IN_TO_LINK, TRACKER_ACCOUNT_CONFLICT
from app.routes.auth.access import owning_user, refresh_proof_after_disconnect
from app.routes.auth.blueprint import auth_bp
from app.routes.auth.helpers import (
    TrackerAccountChoice,
    TrackerAccountConflict,
    TrackerLinkCollision,
    TrackerSignInRequired,
    apply_verified_tracker,
    consume_tracker_attempt,
    resolve_or_create_user,
    save_tracker_connection,
    start_tracker_attempt,
    store_signin_choice,
    store_tracker_claim,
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
        return redirect(url_for("ui.configure", _anchor="accounts"))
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

        fields = {
            "anilist_id": anilist_uid, "anilist_token": token,
            "anilist_username": anilist_username, "anilist_picture": anilist_picture,
        }
        with resolve_or_create_user(session, attempt, "anilist", anilist_uid) as (uid, user):
            user["uid"] = uid
            apply_verified_tracker(user, "anilist", fields)
        invalidate_user_watchlist_cache(uid)
        return {"ok": True, "username": anilist_username}

    except TrackerSignInRequired:
        return {"ok": False, "error": SIGN_IN_TO_LINK}, 403
    except TrackerLinkCollision as collision:
        store_tracker_claim(session, collision, "anilist", anilist_uid, fields)
        return {"ok": False, "claim_url": url_for("ui.configure", _anchor="accounts")}, 409
    except TrackerAccountChoice as choice:
        store_signin_choice(session, choice, "anilist", anilist_uid, fields)
        return {"ok": False, "claim_url": url_for("auth.signin_account_choice")}, 409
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
    if request.method == "POST":
        from app.routes.auth.helpers import same_origin

        if not same_origin():
            return "Forbidden", 403
    user = owning_user(session)
    if not user:
        return redirect(url_for("ui.index"))

    if request.method == "GET":  # a link (e.g. from another site) must never disconnect a tracker
        await flash("Confirmation required to disconnect tracker.", "warning")
        return redirect(url_for("ui.configure", _anchor="accounts"))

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
            return redirect(url_for("ui.configure", _anchor="accounts"))
        invalidate_user_watchlist_cache(user["uid"])
        if still_connected:
            refresh_proof_after_disconnect(session, user)
            await flash("Disconnected from AniList.", "info")
            return redirect(url_for("ui.configure", _anchor="accounts"))
        session.pop("user", None)
        session.pop("playback_auth", None)
        await flash("Disconnected from AniList and logged out.", "info")
    return redirect(url_for("ui.index"))

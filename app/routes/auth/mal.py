import secrets
from datetime import datetime, timedelta

from quart import flash, make_response, redirect, render_template, request, session, url_for

from app.api import mal as mal_api
from app.lib.log import get_logger
from app.routes.auth.blueprint import auth_bp
from app.routes.auth.helpers import resolve_or_create_user
from app.routes.utils import rate_limit
from app.services.db import (
    find_user_by_mal_id,
    get_or_refresh_mal_token,
    get_user,
    invalidate_user_watchlist_cache,
    store_user,
)
from app.services.db.kitsu_grants import get_kitsu_grant
from app.services.db.playback_grants import has_login

logger = get_logger("auth")


@auth_bp.route("/authorization")
@rate_limit(limit=10, period_seconds=60)
async def authorize_mal():
    code_verifier, code_challenge = mal_api.generate_pkce()
    state = secrets.token_urlsafe(32)

    session["code_verifier"] = code_verifier
    session["oauth_state"] = state

    auth_url = mal_api.get_auth_url(code_challenge, state)
    resp = await make_response(await render_template("mal_connecting.html", redirect_url=auth_url))
    resp.headers["Cache-Control"] = "no-store, no-cache, must-revalidate, max-age=0"
    return resp


@auth_bp.route("/callback")
@rate_limit(limit=10, period_seconds=60)
async def mal_callback():
    if request.args.get("error"):
        await flash(request.args.get("message", "MAL authorization failed."), "danger")
        return redirect(url_for("ui.index"))

    # Verify state to prevent CSRF
    req_state = request.args.get("state")
    saved_state = session.pop("oauth_state", None)
    if not saved_state or req_state != saved_state:
        await flash("Authorization failed: Invalid OAuth state (CSRF check failed).", "danger")
        return redirect(url_for("ui.index"))

    if not (code := request.args.get("code")):
        await flash("Invalid callback. Please try again.", "warning")
        return redirect(url_for("ui.index"))

    code_verifier = session.pop("code_verifier", None)
    if not code_verifier:
        await flash("Session error. Please try again.", "warning")
        return redirect(url_for("ui.index"))

    try:
        token_data = await mal_api.get_access_token(code, code_verifier)
        user_info = await mal_api.get_user_details(token_data["access_token"])

        mal_id = str(user_info["id"])

        uid, existing = resolve_or_create_user(session, mal_id, find_user_by_mal_id)

        existing.pop("is_guest", None)
        existing["enable_catalogs"] = True
        existing.setdefault("enable_recommendations", False)
        existing.setdefault("enable_discovery_catalogs", False)
        existing.setdefault("sync_unlisted", True)
        existing.setdefault("show_filler_tags", False)
        existing.setdefault("show_airing_in_synopsis", False)
        existing.setdefault("show_tracking_in_synopsis", False)
        existing.update(
            {
                "uid": uid,
                "mal_id": mal_id,
                "name": user_info.get("name", ""),
                "mal_picture": user_info.get("picture", ""),
                "picture": user_info.get("picture", "") or existing.get("anilist_picture", ""),
                "mal_access_token": token_data["access_token"],
                "mal_refresh_token": token_data["refresh_token"],
                "mal_expires_at": datetime.utcnow() + timedelta(seconds=token_data["expires_in"]),
                "mal_enabled": True if existing.get("mal_token_expired") else existing.get("mal_enabled", True),
                "last_profile_sync": datetime.utcnow(),
            }
        )
        existing.pop("mal_token_expired", None)
        existing.pop("mal_expired_at", None)
        # TODO(phase-6): Replace the full-document save with field updates.
        store_user(existing)

        await flash("Connected to MyAnimeList!", "success")
        return redirect(url_for("ui.configure"))

    except Exception as e:
        logger.error("MAL callback failed: %s", type(e).__name__)
        await flash("Failed to connect to MyAnimeList.", "danger")
        return redirect(url_for("ui.index"))


@auth_bp.route("/refresh-mal")
@rate_limit(limit=10, period_seconds=60)
async def refresh_mal():
    user_session = session.get("user")
    if not user_session:
        await flash("Not logged in.", "warning")
        return redirect(url_for("ui.index"))

    user = get_user(user_session["uid"])
    if not user or not user.get("mal_refresh_token"):
        await flash("No MAL session to refresh.", "danger")
        return redirect(url_for("ui.index"))

    token = await get_or_refresh_mal_token(user_session["uid"], force=True)
    if token:
        await flash("MAL session refreshed.", "success")
    else:
        await flash("Failed to refresh MAL session.", "danger")

    return redirect(url_for("ui.configure"))


@auth_bp.route("/disconnect-mal", methods=["GET", "POST"])
@rate_limit(limit=10, period_seconds=60)
async def disconnect_mal():
    user_session = session.get("user")
    if not user_session:
        return redirect(url_for("ui.index"))

    if request.method == "GET" and request.args.get("confirm") != "1":
        await flash("Confirmation required to disconnect tracker.", "warning")
        return redirect(url_for("ui.configure"))

    user = get_user(user_session["uid"])
    if user:
        user.pop("mal_access_token", None)
        user.pop("mal_refresh_token", None)
        user.pop("mal_expires_at", None)
        user.pop("name", None)
        user.pop("mal_picture", None)
        user.pop("mal_token_expired", None)
        user.pop("mal_expired_at", None)

        kitsu_linked = get_kitsu_grant(user, {"_id": 1}) is not None
        if not user.get("anilist_token") and not user.get("simkl_access_token") and not kitsu_linked and not has_login(user_session["uid"]):
            user.pop("picture", None)
            session.pop("user", None)
            # TODO(phase-6): Replace the full-document save with field updates.
            store_user(user)
            invalidate_user_watchlist_cache(user_session["uid"])
            await flash("Disconnected from MyAnimeList and logged out.", "info")
            return redirect(url_for("ui.index"))
        else:
            user["picture"] = user.get("anilist_picture") or user.get("simkl_avatar") or (user.get("kitsu_avatar") if kitsu_linked else "") or ""
            # TODO(phase-6): Replace the full-document save with field updates.
            store_user(user)
            invalidate_user_watchlist_cache(user_session["uid"])
            await flash("Disconnected from MyAnimeList.", "info")
            return redirect(url_for("ui.configure"))

    return redirect(url_for("ui.index"))

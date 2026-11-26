import base64
import hashlib
import secrets
from datetime import UTC, datetime
from urllib.parse import urlencode

from quart import flash, redirect, request, session, url_for

from app.api import simkl as simkl_api
from app.lib.log import get_logger
from app.lib.notices import SIGN_IN_TO_LINK, TRACKER_ACCOUNT_CONFLICT
from app.lib.simkl_credentials import SIMKL_V2_GRANT_FIELDS, simkl_credentials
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
from app.services.simkl_auth import schedule_simkl_revocation
from app.services.simkl_membership import clear_simkl_membership
from config import Config

logger = get_logger("auth")


@auth_bp.route("/authorize-simkl")
@rate_limit(limit=10, period_seconds=60)
async def authorize_simkl():
    uri = simkl_api.redirect_uri()
    version = "v2" if Config.SIMKL_AUTH_V2_ENABLED else "v1"
    creds = simkl_credentials(version)
    verifier = secrets.token_urlsafe(32) if version == "v2" else None
    try:
        state = start_tracker_attempt(
            session, "simkl", request.args.get("intent", "signin"), verifier=verifier, version=version, redirect_uri=uri,
        )
    except TrackerSignInRequired:
        await flash(SIGN_IN_TO_LINK, "warning")
        return redirect(url_for("ui.configure"))
    params = {"client_id": creds.client_id, "redirect_uri": uri, "response_type": "code", "state": state}
    if verifier:
        challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode("ascii")).digest()).rstrip(b"=").decode("ascii")
        params.update(scope="media:read media:write", code_challenge=challenge, code_challenge_method="S256")
    return redirect(f"{creds.authorize_url}?{urlencode(params)}")


@auth_bp.route("/simkl-callback")
@rate_limit(limit=10, period_seconds=60)
async def simkl_callback():
    attempt = consume_tracker_attempt(session, "simkl", request.args.get("state"))
    if not attempt:
        await flash("Invalid sign-in attempt. Please try again.", "warning")
        return redirect(url_for("ui.index"))

    version = attempt["version"]
    if version == "v2":
        if request.args.get("iss") != "https://simkl.com":
            await flash("Authorization failed: Invalid Simkl issuer.", "danger")
            return redirect(url_for("ui.index"))
        if "error" in request.args:
            await flash("Simkl sign-in cancelled.", "info")
            return redirect(url_for("ui.index"))

    if not (code := request.args.get("code")):
        await flash("Invalid callback. Please try again.", "warning")
        return redirect(url_for("ui.index"))

    try:
        grant_fields = {}
        read_only = False
        if version == "v2":
            data = await simkl_api.exchange_v2_code(code, attempt["verifier"], attempt["redirect_uri"])
            grant_fields = simkl_api.v2_token_fields(data)
            scope = grant_fields.get("simkl_scope") or ""
            grant_fields["simkl_scope"] = scope
            read_only = "media:write" not in scope.split()
            if read_only:
                grant_fields.update(simkl_needs_reconnect=True, simkl_reconnect_reason="read_only_scope")
            token = grant_fields["simkl_access_token"]
        else:
            token = await simkl_api.get_access_token(code)
        if not token:
            await flash("Failed to retrieve access token from Simkl.", "danger")
            return redirect(url_for("ui.index"))

        user_info = await simkl_api.get_user_details(token)
        simkl_id = str(
            user_info.get("account", {}).get("id") or user_info.get("user", {}).get("ids", {}).get("simkl") or ""
        )
        if not simkl_id:
            await flash("Failed to retrieve Simkl user ID.", "danger")
            return redirect(url_for("ui.index"))

        simkl_username = user_info.get("user", {}).get("name") or ""
        simkl_avatar = user_info.get("user", {}).get("avatar") or ""

        with resolve_or_create_user(session, attempt, "simkl", simkl_id) as (uid, user):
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
                    "simkl_id": simkl_id,
                    "simkl_access_token": token,
                    "simkl_username": simkl_username,
                    "simkl_avatar": simkl_avatar,
                    "simkl_enabled": True if user.get("simkl_token_expired") else user.get("simkl_enabled", True),
                    "picture": simkl_avatar
                    or user.get("mal_picture")
                    or user.get("anilist_picture")
                    or user.get("picture")
                    or "",
                    "last_profile_sync": datetime.now(UTC).replace(tzinfo=None),
                }
            )
            previous_refresh_token = _clear_simkl_grant(user)
            if previous_refresh_token or grant_fields:
                user.pop("simkl_last_auth_error_at", None)
                user.pop("simkl_consecutive_auth_errors", None)
            user.update(grant_fields)
        if previous_refresh_token != grant_fields.get("simkl_refresh_token"):
            schedule_simkl_revocation(previous_refresh_token)

        clear_simkl_membership(uid)
        invalidate_user_watchlist_cache(uid)

        if read_only:
            await flash("Simkl connected with read-only access. Reconnect to enable progress sync.", "warning")
        else:
            await flash("Connected to Simkl!", "success")
        return redirect(url_for("ui.configure"))

    except TrackerSignInRequired:
        await flash(SIGN_IN_TO_LINK, "warning")
        return redirect(url_for("ui.configure"))
    except TrackerAccountConflict:
        await flash(TRACKER_ACCOUNT_CONFLICT, "warning")
        return redirect(url_for("ui.configure"))
    except Exception as e:
        logger.error("Simkl callback failed: %s", type(e).__name__)
        await flash("Failed to connect to Simkl.", "danger")
        return redirect(url_for("ui.index"))


def _clear_simkl_grant(user: dict) -> str | None:
    refresh_token = user.get("simkl_refresh_token")
    for field in (
        *SIMKL_V2_GRANT_FIELDS, "simkl_token_expired", "simkl_expired_at",
        "simkl_refresh_lock_until", "simkl_refresh_lock_owner",
    ):
        user.pop(field, None)
    return refresh_token


@auth_bp.route("/disconnect-simkl", methods=["GET", "POST"])
@rate_limit(limit=10, period_seconds=60)
async def disconnect_simkl():
    user = owning_user(session)
    if not user:
        return redirect(url_for("ui.index"))

    if request.method == "GET" and request.args.get("confirm") != "1":
        await flash("Confirmation required to disconnect tracker.", "warning")
        return redirect(url_for("ui.configure"))

    if user:
        original = user.copy()
        user.pop("simkl_access_token", None)
        user.pop("simkl_username", None)
        user.pop("simkl_avatar", None)
        refresh_token = _clear_simkl_grant(user)
        if refresh_token:
            user.pop("simkl_last_auth_error_at", None)
            user.pop("simkl_consecutive_auth_errors", None)
        kitsu_linked = get_kitsu_grant(user, {"_id": 1}) is not None
        still_connected = user.get("mal_access_token") or user.get("anilist_token") or kitsu_linked or has_login(user["uid"])
        if still_connected:
            user["picture"] = user.get("mal_picture") or user.get("anilist_picture") or (user.get("kitsu_avatar") if kitsu_linked else "") or ""
        else:
            user.pop("picture", None)

        if not save_tracker_connection("simkl", original, user):
            await flash("Failed to disconnect from Simkl.", "danger")
            return redirect(url_for("ui.configure"))

        schedule_simkl_revocation(refresh_token)
        clear_simkl_membership(str(user.get("uid") or user["uid"]))
        invalidate_user_watchlist_cache(user["uid"])
        if still_connected:
            await flash("Disconnected from Simkl.", "info")
            return redirect(url_for("ui.configure"))
        session.pop("user", None)
        session.pop("playback_auth", None)
        await flash("Disconnected from Simkl and logged out.", "info")
        return redirect(url_for("ui.index"))

    return redirect(url_for("ui.index"))

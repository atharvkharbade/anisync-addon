import asyncio
import secrets
import sys
from datetime import UTC, datetime, timedelta
from hmac import compare_digest

from quart import flash, make_response, redirect, render_template, request, session, url_for

from app.api import nuvio
from app.lib.addon_url import manifest_url as build_manifest_url
from app.lib.catalog_defaults import DISCOVERY_CATALOG_IDS, new_episode_badge_enabled
from app.lib.catalog_posters import collapse_editor_slots, recommendation_editor_rows
from app.lib.log import get_logger
from app.lib.notices import (
    GUEST_SETTINGS_NOTICE,
    GUEST_SIGN_OUT_FIRST,
    INSTALL_DELIVERY_LABELS,
    RESET_COMPLETE,
    RESET_CONFIRMATION,
    RESET_FAILED,
    RESET_INSTALL_LINK,
    RESET_LIMIT,
    RESET_REOPEN,
    SIGN_IN_ADDON_CONTINUES,
    SIGN_IN_PREVIOUS_TRACKER,
    SIGN_IN_TITLE,
)
from app.lib.simkl_credentials import simkl_version_for_token
from app.lib.starter_lineups import (
    CATALOG_EDITOR_ROWS,
    CATALOG_TITLE_LANGUAGES,
    build_starter_lineups,
    has_catalog_editor,
)
from app.routes.auth.access import (
    CONFIGURE_STARTER,
    PROOF,
    SETTINGS_ATTEMPT,
    can_edit_settings,
    guest_settings_proof,
    owning_user,
    remember_settings_target,
    session_uid,
    settings_target,
)
from app.routes.auth.helpers import CLAIM_SESSION_KEY
from app.routes.auth.tracker_claims import pending_tracker_claim
from app.routes.auth.tracker_transfers import transfer_in_progress
from app.routes.utils import rate_limit
from app.services.db import get_user as _db_get_user
from app.services.db import get_user_by_manifest_token as _db_get_user_by_manifest_token
from app.services.db import is_anilist_in_cooldown
from app.services.db.account_cleanup import (
    account_cache_keys,
    clear_deleted_account,
    finish_pending_deletion,
    record_pending_deletion,
    retire_prefixed_install_key,
)
from app.services.db.install_links import DELIVERY, ResetConflict, ResetLimit, rotate_install_link
from app.services.db.kitsu_grants import get_kitsu_grant
from app.services.db.playback_grants import (
    PROVIDERS,
    LinkConflict,
    account_lock,
    grants,
    owns_account,
    tracker_authorities,
)
from app.services.db.users import insert_user
from app.services.simkl_auth import schedule_simkl_revocation
from app.services.stremio_catalog_push import start_push
from config import Config

from .blueprint import ANIME_GENRES, _render, ui_bp
from .config_form import handle_configure_form

logger = get_logger("http")


def get_user(uid):
    ui_mod = sys.modules.get("app.routes.ui")
    if ui_mod and hasattr(ui_mod, "get_user"):
        return ui_mod.get_user(uid)
    return _db_get_user(uid)


def get_user_by_manifest_token(token: str):
    ui_mod = sys.modules.get("app.routes.ui")
    if ui_mod and hasattr(ui_mod, "get_user_by_manifest_token"):
        return ui_mod.get_user_by_manifest_token(token)
    return _db_get_user_by_manifest_token(token)


def _get_sync_task():
    ui_mod = sys.modules.get("app.routes.ui")
    if ui_mod and hasattr(ui_mod, "sync_user_profiles_task"):
        return ui_mod.sync_user_profiles_task
    from .profile_sync import sync_user_profiles_task

    return sync_user_profiles_task


@ui_bp.route("/")
@rate_limit(limit=30, period_seconds=60)
async def index():
    user = _settings_session_user()
    if user and can_edit_settings(user, session):
        return redirect(url_for("ui.configure"))
    resp = await make_response(await render_template(
        "index.html", playback_entry=True, playback_grants={}, playback_signin_intent="signin",
        nuvio_config=nuvio.browser_config(),
    ))
    resp.headers["Cache-Control"] = "no-store, no-cache, must-revalidate, max-age=0"
    return resp


@ui_bp.route("/guest-login")
@rate_limit(limit=10, period_seconds=60)
async def guest_login():
    user = _settings_session_user()
    if user and can_edit_settings(user, session):
        return redirect(url_for("ui.configure"))

    guest_uid = f"guest_{secrets.token_hex(8)}"
    guest_user = {
        "uid": guest_uid,
        "username": "Guest User",
        "is_guest": True,
        "enable_discovery_catalogs": True,
        "discover_source": "blend",
        "enable_catalogs": False,
        "enable_recommendations": False,
        "enable_search": True,
        "hide_nsfw": True,
        "title_language": "english",
        "metadata_language": "eng",
        "metadata_provider": "kitsu",
        "meta_synopsis_provider": "kitsu",
        "meta_episodes_provider": "anizp",
        "meta_poster_provider": "auto",
        "meta_backdrop_provider": "auto",
        "meta_artwork_provider": "anilist",
        "meta_airing_provider": "anilist",
        "catalogs": ["anisync_search", *DISCOVERY_CATALOG_IDS],
        "enable_dubbed_catalogs": False,
        "dubbed_language": "english",
        "created_at": datetime.now(UTC).replace(tzinfo=None),
    }
    if not insert_user(guest_user):
        await flash("Could not create a guest session. Please try again.", "danger")
        return redirect(url_for("ui.index"))
    _start_guest_settings(guest_user)
    session["is_new_user"] = True
    session[CONFIGURE_STARTER] = str(guest_user["uid"])
    return redirect(url_for("ui.configure"))


def _settings_session_user() -> dict | None:
    uid = session_uid(session)
    user = get_user(uid) if uid else None
    return user if user and str(user["uid"]) == uid else None


def _start_guest_settings(user: dict) -> None:
    if hasattr(session, "rotate"):
        session.rotate()
    session["user"] = {"uid": str(user["uid"]), "is_guest": True}
    session[PROOF] = guest_settings_proof(user)
    session.pop("install_link_csrf", None)
    session.pop("rec_refresh_csrf", None)
    session.pop(SETTINGS_ATTEMPT, None)
    session.pop("tracker_attempt_binding", None)
    session.pop(CLAIM_SESSION_KEY, None)
    session.pop(CONFIGURE_STARTER, None)


async def _settings_signin(user: dict):
    tracker_methods = []
    playback_providers = []
    kitsu_signin_available = not user.get("is_guest") and bool(user.get("kitsu_user_id"))
    if not user.get("is_guest"):
        uid = str(user["uid"])
        remember_settings_target(session, uid)
        pins = tracker_authorities(uid)
        for provider, label, prefix in (
            ("mal", "MyAnimeList", None), ("anilist", "AniList", "al_"), ("simkl", "Simkl", "simkl_"),
        ):
            if user.get(f"{provider}_id") or pins.get(provider) or (prefix and uid.startswith(prefix)):
                tracker_methods.append((f"auth.authorize_{provider}", label))
        for provider, label in (("stremio", "Stremio"), ("nuvio", "Nuvio")):
            if grants(provider).find_one({"_id": uid, "login_enabled": True}, {"_id": 1}):
                playback_providers.append((provider, label))

    headers = {"Cache-Control": "no-store", "Referrer-Policy": "no-referrer"}
    if request.method == "POST" and (request.is_json or request.accept_mimetypes.best == "application/json"):
        return {"status": "error", "message": SIGN_IN_TITLE, "sign_in_url": url_for("ui.configure", sign_in=1)}, 403, headers
    guidance = None
    if user.get("is_guest"):
        guidance = GUEST_SIGN_OUT_FIRST
    elif not (tracker_methods or kitsu_signin_available or playback_providers):
        guidance = SIGN_IN_PREVIOUS_TRACKER
    html = await render_template(
        "configure_signin.html", title=SIGN_IN_TITLE, explanation=SIGN_IN_ADDON_CONTINUES, guidance=guidance,
        tracker_methods=tracker_methods, kitsu_signin_available=kitsu_signin_available,
        playback_providers=playback_providers, playback_grants={},
        playback_entry=True, playback_signin_intent="settings", nuvio_config=nuvio.browser_config(),
    )
    return html, 403 if request.method == "POST" else 200, headers


@ui_bp.route("/configure", methods=["GET", "POST"])
@ui_bp.route("/<user_id>/configure", methods=["GET", "POST"])
@rate_limit(limit=30, period_seconds=60)
async def configure(user_id: str = ""):
    current = _settings_session_user()
    if not user_id and request.method == "GET" and request.args.get("sign_in") == "1":
        target = settings_target(session)
        user = get_user(target) if target else None
        if user and str(user["uid"]) == target:
            return await _settings_signin(user)

    user = current
    if user_id:
        user = get_user_by_manifest_token(user_id)
        if not user and current and not current.get("is_guest") and user_id == str(current["uid"]):
            user = current
    elif request.method == "POST":
        form = await request.form
        supplied_token = form.get("manifest_token")
        if supplied_token:
            user = get_user_by_manifest_token(supplied_token)

    if not user:
        if request.accept_mimetypes.best == "application/json" or request.is_json:
            return {"status": "error", "message": SIGN_IN_TITLE}, 401, {"Cache-Control": "no-store"}
        return redirect(url_for("ui.index"))

    if not can_edit_settings(user, session):
        bearer_guest = user.get("is_guest") and (user_id or request.method == "POST")
        unrelated = current and str(current["uid"]) != str(user["uid"]) and can_edit_settings(current, session)
        if bearer_guest and not unrelated:
            _start_guest_settings(user)
        else:
            return await _settings_signin(user)

    uid = user["uid"]

    # Time-gated background profile sync (once every 7 days)
    last_sync = user.get("last_profile_sync")
    now_check = datetime.now(UTC).replace(tzinfo=None)
    if not user.get("is_guest") and (not last_sync or (now_check - last_sync) > timedelta(days=7)):
        asyncio.create_task(_get_sync_task()(uid))

    if request.method == "POST":
        form = await request.form
        json_res = await handle_configure_form(user, form)
        if json_res:
            return json_res

    token_or_uid = user.get("manifest_token") or uid
    manifest_url = build_manifest_url(user)
    manifest_magnet = f"stremio://{Config.REDIRECT_URL}/{token_or_uid}/manifest.json"

    from app.lib.languages import SUPPORTED_METADATA_LANGUAGES, normalize_metadata_language
    from app.services.dub_service import SUPPORTED_DUB_LANGUAGES

    simkl_token = user.get("simkl_access_token")
    simkl_reconnect_reason = None
    if user.get("simkl_needs_reconnect"):
        simkl_reconnect_reason = user.get("simkl_reconnect_reason")
    elif (
        Config.SIMKL_AUTH_V2_ENABLED
        and simkl_token
        and user.get("simkl_token_version", "v1") == "v1"
        and simkl_version_for_token(simkl_token) == "v1"
    ):
        simkl_reconnect_reason = "legacy_login"

    from app.services.recommendations.slots import live_row_apps, normalize_slot_settings
    from app.services.recommendations.themes import normalize_theme_settings, theme_count

    # The tokens are read too, so a login that can't be opened shows as expired.
    kitsu_grant = get_kitsu_grant(user, {"token_expired": 1, "access_token": 1, "refresh_token": 1})
    kitsu_connected = kitsu_grant is not None
    kitsu_expired = bool(kitsu_grant and kitsu_grant.get("token_expired"))
    simkl_reconnect_needed = bool(user.get("simkl_needs_reconnect") or simkl_reconnect_reason)
    starter_eligible = session.pop(CONFIGURE_STARTER, None) == str(uid)
    configure_user = normalize_theme_settings(normalize_slot_settings(user, for_configure=True), for_configure=True)
    catalog_editor_visible = has_catalog_editor(user, kitsu_connected)
    anilist_custom_lists = list(user.get("anilist_custom_lists") or [])
    snapshot_id = user.get("anilist_custom_lists_user_id")
    if snapshot_id and user.get("anilist_id") and str(user["anilist_id"]) != snapshot_id:
        anilist_custom_lists = []
    if (
        catalog_editor_visible
        and not user.get("is_guest")
        and user.get("anilist_token")
        and user.get("anilist_enabled", True)
        and not user.get("anilist_token_expired")
        and not is_anilist_in_cooldown(user)
    ):
        try:
            from app.api import anilist as anilist_api
            from app.routes.catalog.watchlist.common import get_cached_anilist_custom_list_names

            al_uid = user.get("anilist_id")
            if not al_uid:
                viewer = await anilist_api.get_viewer(user["anilist_token"])
                al_uid = viewer.get("id")
            if al_uid:
                anilist_custom_lists = await get_cached_anilist_custom_list_names(
                    str(uid), user["anilist_token"], int(al_uid)
                )
        except Exception as error:
            logger.warning("Could not discover AniList custom lists: %s", type(error).__name__)
    rec_live_names, catalog_rows = (
        recommendation_editor_rows(configure_user, include_inactive_themes=True)
        if catalog_editor_visible else (False, CATALOG_EDITOR_ROWS)
    )
    if catalog_editor_visible and anilist_custom_lists:
        merged_rows = []
        inserted = False
        for row in catalog_rows:
            merged_rows.append(row)
            if row[0] == "anilist_favourites":
                for cl in anilist_custom_lists:
                    merged_rows.append((f"anilist_custom_{cl['key']}", f"AniList: {cl['name']}", "anilist"))
                inserted = True
        if not inserted:
            for cl in anilist_custom_lists:
                merged_rows.append((f"anilist_custom_{cl['key']}", f"AniList: {cl['name']}", "anilist"))
        catalog_rows = tuple(merged_rows)
    if catalog_editor_visible and not user.get("is_guest") and user.get("custom_catalogs"):
        custom_rows = [
            (entry["id"], entry["name"], "custom")
            for entry in user.get("custom_catalogs") or []
            if isinstance(entry, dict) and entry.get("id") and entry.get("name")
        ]
        if custom_rows:
            catalog_rows = (*catalog_rows, *custom_rows)
    if catalog_editor_visible and not rec_live_names:
        configure_user = collapse_editor_slots(configure_user)
    starter = None
    if catalog_editor_visible:
        starter = build_starter_lineups(
            configure_user, kitsu_connected=kitsu_connected, kitsu_expired=kitsu_expired,
            simkl_reconnect_needed=simkl_reconnect_needed, first_run=starter_eligible,
            live_slots=bool(rec_live_names),
        )
    configure_user["rec_theme_rows"] = theme_count(user.get("rec_theme_rows"))
    playback_grants = {}
    playback_owner = False
    if not user.get("is_guest"):
        try:
            from app.services import watched_push

            fields = dict.fromkeys((
                "email_hint", "profile_name", "expired", "push_enabled", "login_enabled", "can_manage_addons",
                "watched_sync_enabled", "resume_sync_enabled", "watched_synced_at", "watched_sync_status",
                "watched_sync_counts", "watched_sync_items", "watched_sync_progress", "watched_sync_reason",
            ), 1)
            playback_grants = {provider: grants(provider).find_one({"_id": uid}, fields) for provider in PROVIDERS}
            for grant in playback_grants.values():
                if isinstance(grant, dict):
                    grant["watched_sync_progress"] = watched_push.fresh_progress(grant)
            playback_owner = owns_account(user, session.get("playback_auth"))
        except Exception as error:
            logger.warning("Could not read playback connection status: %s", type(error).__name__)
    from app.lib.anilist_vocab import (
        ANILIST_CURATED_TAGS,
        ANILIST_FORMATS,
        ANILIST_GENRES,
        ANILIST_SEASONS,
        ANILIST_SORTS,
        ANILIST_STATUSES,
    )
    from app.services.show_details import normalize_cast_source
    from app.services.spoiler_protection import normalize_spoiler_protection
    from app.services.tmdb import CONTENT_REGIONS, normalize_content_region
    from app.services.tracker_compare import count_connected_trackers

    from app.services.db.events import tracking_events_enabled

    resp = await make_response(
        await _render(
            "configure.html",
            content_regions=CONTENT_REGIONS,
            playback_events_enabled=tracking_events_enabled(user),
            spoiler_protection=normalize_spoiler_protection(user.get("spoiler_protection")),
            cast_source=normalize_cast_source(user.get("cast_source")),
            tmdb_streaming_available=bool(Config.TMDB_READ_TOKEN or Config.TMDB_API_KEY),
            compare_trackers_available=(not user.get("is_guest") and count_connected_trackers(user, kitsu_grant) >= 2),
            content_region=normalize_content_region(user.get("content_region")),
            user=configure_user,
            new_episode_badge_enabled=new_episode_badge_enabled(user),
            starter_eligible=starter_eligible,
            starter=starter,
            catalog_editor_visible=catalog_editor_visible,
            catalog_editor_rows=catalog_rows,
            anilist_vocab={
                "genres": ANILIST_GENRES,
                "tags": ANILIST_CURATED_TAGS,
                "formats": ANILIST_FORMATS,
                "statuses": ANILIST_STATUSES,
                "seasons": ANILIST_SEASONS,
                "sorts": ANILIST_SORTS,
            },
            rec_live_names=rec_live_names,
            catalog_title_languages=CATALOG_TITLE_LANGUAGES,
            tracker_claim=pending_tracker_claim(session, user),
            kitsu_connected=kitsu_connected,
            kitsu_expired=kitsu_expired,
            playback_grants=playback_grants,
            playback_owner=playback_owner,
            install_reset_csrf=session.setdefault("install_link_csrf", secrets.token_urlsafe(32)) if playback_owner else None,
            rec_refresh_csrf=session.setdefault("rec_refresh_csrf", secrets.token_urlsafe(32)) if playback_owner else None,
            rec_refresh_apps=" or ".join(live_row_apps(uid)) if rec_live_names else "",
            install_reset_label=RESET_INSTALL_LINK,
            install_reset_confirmation=RESET_CONFIRMATION,
            install_delivery_labels=INSTALL_DELIVERY_LABELS,
            install_delivery=user.get(DELIVERY) if playback_owner else None,
            playback_guest=bool(user.get("is_guest")),
            guest_settings_notice=GUEST_SETTINGS_NOTICE if user.get("is_guest") else None,
            nuvio_config=nuvio.browser_config(),
            nuvio_watched_sync_available=Config.NUVIO_WATCHED_SYNC_ENABLED,
            simkl_reconnect_needed=simkl_reconnect_needed,
            simkl_reconnect_reason=simkl_reconnect_reason,
            manifest_url=manifest_url,
            manifest_magnet=manifest_magnet,
            anime_genres=ANIME_GENRES,
            supported_dub_languages=SUPPORTED_DUB_LANGUAGES,
            supported_metadata_languages=SUPPORTED_METADATA_LANGUAGES,
            cur_metadata_language=normalize_metadata_language(user.get("metadata_language")),
        )
    )
    resp.headers["Cache-Control"] = "no-store, no-cache, must-revalidate, max-age=0"
    # same-origin, not no-referrer: under no-referrer, browsers send "Origin: null" on this page's own
    # form posts (e.g. Disconnect), which the same-origin check rightly refuses.
    resp.headers["Referrer-Policy"] = "same-origin"
    return resp


@ui_bp.post("/configure/reset-install-link")
@rate_limit(limit=10, period_seconds=60)
async def reset_install_link():
    owner = owning_user(session)
    if not owner:
        return SIGN_IN_TITLE, 403, {"Cache-Control": "no-store"}
    supplied = (await request.form).get("csrf_token", "")
    expected = session.get("install_link_csrf")
    if not expected or not supplied.isascii() or not compare_digest(supplied, expected):
        return RESET_REOPEN, 403, {"Cache-Control": "no-store"}

    uid = str(owner["uid"])
    try:
        with account_lock(uid):
            user = owning_user(session)
            if not user or str(user["uid"]) != uid:
                return SIGN_IN_TITLE, 403, {"Cache-Control": "no-store"}
            rotate_install_link(user)
    except ResetLimit:
        return RESET_LIMIT, 429, {"Cache-Control": "no-store"}
    except (ResetConflict, LinkConflict):
        return RESET_FAILED, 409, {"Cache-Control": "no-store"}
    except Exception as error:
        logger.warning("Install link reset failed: %s", type(error).__name__)
        return RESET_FAILED, 503, {"Cache-Control": "no-store"}

    start_push(uid)
    await flash(RESET_COMPLETE, "success")
    response = redirect(url_for("ui.configure"), code=303)
    response.headers["Cache-Control"] = "no-store"
    return response


@ui_bp.post("/configure/refresh-rows")
@rate_limit(limit=10, period_seconds=60)
async def refresh_recommendation_rows():
    """"Refresh my rows": new shows for the "Because you watched" rows now, not at the daily rotation."""
    headers = {"Cache-Control": "no-store"}
    owner = owning_user(session)
    if not owner:
        return {"status": "error", "message": SIGN_IN_TITLE}, 403, headers
    supplied = (await request.form).get("csrf_token", "")
    expected = session.get("rec_refresh_csrf")
    if not expected or not supplied.isascii() or not compare_digest(supplied, expected):
        return {"status": "error", "message": "Reload the page and try again."}, 403, headers
    from app.services.recommendations import request_row_refresh

    try:
        status, wait = request_row_refresh(owner)
    except Exception as error:
        logger.warning("Row refresh failed: %s", type(error).__name__)
        return {"status": "error", "message": "Couldn't refresh right now. Try again in a moment."}, 503, headers
    if status == "off":
        return {"status": "error", "message": "Turn on recommendations and save first."}, 409, headers
    if status == "cooldown":
        return {"status": "cooldown", "retry_after": wait}, 429, headers
    return {"status": "started"}, 202, headers


@ui_bp.route("/delete-account", methods=["POST"])
@rate_limit(limit=10, period_seconds=60)
async def delete_account():
    from app.routes.auth.helpers import same_origin

    if not same_origin():
        return "Forbidden", 403
    owner = owning_user(session)
    if not owner:
        await flash(SIGN_IN_TITLE, "warning")
        return redirect(url_for("ui.configure"))

    uid = str(owner["uid"])
    try:
        from app.services.db import db, users_collection
        from app.services.db.users import user_document_selector

        with account_lock(uid):
            user = owning_user(session)
            if not user or str(user["uid"]) != uid:
                await flash(SIGN_IN_TITLE, "warning")
                return redirect(url_for("ui.configure"))
            if transfer_in_progress(uid):
                await flash("Sign in with your tracker to finish moving your settings first.", "warning")
                return redirect(url_for("ui.configure"))
            keys = account_cache_keys(user)
            record_pending_deletion(db, uid, keys)
            retire_prefixed_install_key(db, uid)
            if not users_collection.delete_one(user_document_selector(user)).deleted_count:
                finish_pending_deletion(db, uid)
                return redirect(url_for("ui.configure"))
            clear_deleted_account(db, uid, keys)
            finish_pending_deletion(db, uid)
            schedule_simkl_revocation(user.get("simkl_refresh_token"))

        session.clear()
        session["account_deleted"] = True
        await flash("User records deleted successfully.", "success")
    except Exception:
        logger.exception("Failed to delete account")
        await flash("Failed to delete user records. Please try again.", "danger")

    return redirect(url_for("ui.index"))


@ui_bp.route("/configure/compare", methods=["GET"])
@rate_limit(limit=20, period_seconds=60)
async def compare_trackers():
    """Owner-only read-only comparison across connected anime trackers."""
    user = owning_user(session)
    if not user:
        response = redirect(url_for("ui.index"))
        response.headers["Cache-Control"] = "no-store"
        return response

    view = (request.args.get("view") or "").strip().lower() or None
    only_diff = "1" in request.args.getlist("only_diff") if "only_diff" in request.args else True
    compare = (request.args.get("compare") or "").strip().lower()
    tracker_filter = (request.args.get("tracker") or "").strip().lower()
    title_lang = (request.args.get("lang") or "").strip().lower() or None
    search_query = (request.args.get("q") or "").strip()
    refresh = request.args.get("refresh") == "1"
    try:
        page = max(1, int(request.args.get("page", "1")))
    except (TypeError, ValueError):
        page = 1

    from app.services.tracker_compare import build_tracker_comparison

    comparison = await build_tracker_comparison(
        user,
        only_diff=only_diff,
        tracker_filter=tracker_filter,
        compare=compare,
        view=view,
        page=page,
        title_lang=title_lang,
        search_query=search_query,
        refresh=refresh,
    )
    resp = await make_response(await _render("configure/compare.html", user=user, comparison=comparison))
    resp.headers["Cache-Control"] = "no-store, no-cache, must-revalidate, max-age=0"
    # same-origin, not no-referrer: under no-referrer, browsers send "Origin: null" on this page's own
    # form posts (e.g. Disconnect), which the same-origin check rightly refuses.
    resp.headers["Referrer-Policy"] = "same-origin"
    return resp

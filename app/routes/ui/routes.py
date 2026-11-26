import asyncio
import logging
import secrets
import sys
from contextlib import ExitStack
from datetime import UTC, datetime, timedelta

from quart import flash, make_response, redirect, request, session, url_for

from app.api import nuvio
from app.lib.addon_url import manifest_url as build_manifest_url
from app.lib.simkl_credentials import simkl_version_for_token
from app.routes.utils import rate_limit
from app.services.db import get_user as _db_get_user
from app.services.db import get_user_by_manifest_token as _db_get_user_by_manifest_token
from app.services.db import store_user as _db_store_user
from app.services.db.kitsu_grants import get_kitsu_grant
from app.services.db.playback_grants import PROVIDERS, clear_accounts, grants, has_login, lock_accounts, owns_account
from app.services.simkl_auth import schedule_simkl_revocation
from app.services.simkl_membership import SIMKL_MEMBERSHIP_COLLECTION
from config import Config

from .blueprint import ANIME_GENRES, _render, ui_bp
from .config_form import handle_configure_form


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


def store_user(user):
    ui_mod = sys.modules.get("app.routes.ui")
    if ui_mod and hasattr(ui_mod, "store_user"):
        return ui_mod.store_user(user)
    return _db_store_user(user)


def _get_sync_task():
    ui_mod = sys.modules.get("app.routes.ui")
    if ui_mod and hasattr(ui_mod, "sync_user_profiles_task"):
        return ui_mod.sync_user_profiles_task
    from .profile_sync import sync_user_profiles_task

    return sync_user_profiles_task


@ui_bp.route("/")
@rate_limit(limit=30, period_seconds=60)
async def index():
    user_session = session.get("user")
    if user_session and "uid" in user_session:
        user = get_user(user_session["uid"])
        if user:
            return redirect(url_for("ui.configure"))
        session.pop("user", None)
    resp = await make_response(await _render(
        "index.html", playback_entry=True, playback_grants={}, nuvio_config=nuvio.browser_config(),
    ))
    resp.headers["Cache-Control"] = "no-store, no-cache, must-revalidate, max-age=0"
    return resp


@ui_bp.route("/guest-login")
@rate_limit(limit=10, period_seconds=60)
async def guest_login():
    user_session = session.get("user")
    if user_session and user_session.get("uid"):
        user = get_user(user_session["uid"])
        if user:
            return redirect(url_for("ui.configure"))
        session.pop("user", None)

    guest_uid = f"guest_{secrets.token_hex(8)}"
    guest_user = {
        "uid": guest_uid,
        "username": "Guest User",
        "is_guest": True,
        "enable_discovery_catalogs": True,
        "enable_catalogs": False,
        "enable_recommendations": False,
        "enable_search": True,
        "hide_nsfw": True,
        "title_language": "english",
        "metadata_language": "eng",
        "metadata_provider": "kitsu",
        "meta_synopsis_provider": "kitsu",
        "meta_episodes_provider": "anizp",
        "meta_poster_provider": "anilist",
        "meta_backdrop_provider": "cinemeta",
        "meta_artwork_provider": "anilist",
        "meta_airing_provider": "anilist",
        "catalogs": [
            "anisync_search",
            "anisync_spotlight",
            "anisync_schedule",
            "anisync_seasonal",
            "anisync_trending",
            "anisync_top_airing",
            "anisync_highest_rated",
            "anisync_most_popular",
        ],
        "enable_dubbed_catalogs": False,
        "dubbed_language": "english",
        "created_at": datetime.now(UTC).replace(tzinfo=None),
    }
    store_user(guest_user)
    session["user"] = {"uid": guest_uid, "username": "Guest User", "is_guest": True}
    session.pop("playback_auth", None)
    session["is_new_user"] = True
    return redirect(url_for("ui.configure"))


def _record_configure_origin(uid: str) -> None:
    proof = session.get("playback_auth") or {}
    if proof.get("uid") != uid:
        session["playback_auth"] = {"uid": uid, "provider": "manifest"}


@ui_bp.route("/configure", methods=["GET", "POST"])
@ui_bp.route("/<user_id>/configure", methods=["GET", "POST"])
@rate_limit(limit=30, period_seconds=60)
async def configure(user_id: str = ""):
    if user_id:
        # a. Secure manifest_token match (O(1) index lookup)
        existing_user = get_user_by_manifest_token(user_id)
        if existing_user:
            _record_configure_origin(existing_user["uid"])
            session["user"] = {
                "uid": existing_user["uid"],
                "username": existing_user.get("username") or existing_user.get("mal_username") or "User",
                "is_guest": existing_user.get("is_guest", False),
            }
            user_session = session["user"]
        # b. Legitimate guest: only accept if already existing in DB (prevent arbitrary guest auto-creation)
        elif user_id.startswith("guest_"):
            from app.services.db import users_collection

            existing_guest = users_collection.find_one({"uid": user_id, "is_guest": True})
            if existing_guest:
                _record_configure_origin(existing_guest["uid"])
                session["user"] = {
                    "uid": existing_guest["uid"],
                    "username": existing_guest.get("username") or "Guest User",
                    "is_guest": True,
                }
                user_session = session["user"]
            else:
                await flash("Please log in again to open your settings.", "info")
                return redirect(url_for("ui.index"))
        else:
            # c. Legacy UID match only permitted if the browser session already owns this account
            existing_user = get_user(user_id)
            if existing_user and session.get("user", {}).get("uid") == existing_user.get("uid"):
                user_session = session["user"]
            else:
                # d. Unauthenticated access using raw UID: never write session, redirect to index
                await flash("Please log in again to open your settings.", "info")
                return redirect(url_for("ui.index"))
    else:
        user_session = session.get("user")

    # Fallback for AJAX / POST if session cookie wasn't provided or expired: strictly accept manifest_token
    if not user_session and request.method == "POST":
        form_data = await request.form
        manifest_token = form_data.get("manifest_token")
        if manifest_token:
            existing_user = get_user_by_manifest_token(manifest_token)
            if existing_user:
                _record_configure_origin(existing_user["uid"])
                session["user"] = {
                    "uid": existing_user["uid"],
                    "username": existing_user.get("username") or existing_user.get("mal_username") or "User",
                    "is_guest": existing_user.get("is_guest", False),
                }
                user_session = session["user"]

    if not user_session:
        if request.headers.get("Accept") == "application/json" or request.is_json:
            return {"status": "error", "message": "Session expired or invalid. Please reload the page."}, 401
        return redirect(url_for("ui.index"))

    user = get_user(user_session.get("uid", ""))
    if not user:
        session.pop("user", None)
        if request.headers.get("Accept") == "application/json" or request.is_json:
            return {"status": "error", "message": "User not found. Please log in again."}, 401
        await flash("User not found. Please log in again.", "danger")
        return redirect(url_for("ui.index"))

    uid = user["uid"]
    _record_configure_origin(uid)

    # Time-gated background profile sync (once every 7 days)
    last_sync = user.get("last_profile_sync")
    now_check = datetime.now(UTC).replace(tzinfo=None)
    if not user.get("is_guest") and (not last_sync or (now_check - last_sync) > timedelta(days=7)):
        asyncio.create_task(_get_sync_task()(uid))

    token_or_uid = user.get("manifest_token") or uid
    manifest_url = build_manifest_url(user)
    manifest_magnet = f"stremio://{Config.REDIRECT_URL}/{token_or_uid}/manifest.json"

    if request.method == "POST":
        form = await request.form
        json_res = await handle_configure_form(user, form)
        if json_res:
            return json_res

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

    from app.services.recommendations.slots import normalize_slot_settings

    kitsu_grant = get_kitsu_grant(user, {"token_expired": 1})
    playback_grants = {}
    playback_owner = False
    if not user.get("is_guest"):
        try:
            fields = dict.fromkeys((
                "email_hint", "profile_name", "expired", "push_enabled", "login_enabled",
                "watched_sync_enabled", "watched_synced_at", "watched_sync_status", "watched_sync_counts",
            ), 1)
            playback_grants = {provider: grants(provider).find_one({"_id": uid}, fields) for provider in PROVIDERS}
            playback_owner = owns_account(user, session.get("playback_auth"))
        except Exception as error:
            logging.warning("Could not read playback connection status: %s", type(error).__name__)
    resp = await make_response(
        await _render(
            "configure.html",
            user=normalize_slot_settings(user, for_configure=True),
            kitsu_connected=kitsu_grant is not None,
            kitsu_expired=bool(kitsu_grant and kitsu_grant.get("token_expired")),
            playback_grants=playback_grants,
            playback_owner=playback_owner,
            playback_guest=bool(user.get("is_guest")),
            nuvio_config=nuvio.browser_config(),
            nuvio_watched_sync_available=Config.NUVIO_WATCHED_SYNC_ENABLED,
            simkl_reconnect_needed=bool(user.get("simkl_needs_reconnect") or simkl_reconnect_reason),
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
    return resp


@ui_bp.route("/delete-account", methods=["POST"])
@rate_limit(limit=10, period_seconds=60)
async def delete_account():
    user_session = session.get("user")
    if not user_session or not user_session.get("uid"):
        await flash("You must be logged in to delete an account.", "danger")
        return redirect(url_for("ui.index"))

    uid = str(user_session["uid"])

    try:
        from app.services.db import db, users_collection

        # 1. Locate authenticated user document and their manifest token
        user_doc = get_user(uid)
        manifest_token = user_doc.get("manifest_token") if user_doc else None

        query_conditions = [{"uid": uid}, {"_id": uid}]
        if manifest_token:
            query_conditions.append({"manifest_token": str(manifest_token)})

        matched_users = list(users_collection.find({"$or": query_conditions}))

        uids_to_delete = {uid}
        canonical_uids = {uid}
        cache_tokens = {str(manifest_token)} if manifest_token else set()

        tracker_query_or = []
        for u in matched_users:
            if u.get("manifest_token"):
                cache_tokens.add(str(u["manifest_token"]))
            if u.get("uid"):
                canonical_uids.add(str(u["uid"]))
                uids_to_delete.add(str(u["uid"]))
            if u.get("mal_id"):
                tracker_query_or.append({"mal_id": str(u["mal_id"])})
                uids_to_delete.add(str(u["mal_id"]))
            if u.get("anilist_id"):
                tracker_query_or.append({"anilist_id": str(u["anilist_id"])})
                uids_to_delete.add(str(u["anilist_id"]))
                uids_to_delete.add(f"al_{u['anilist_id']}")
            if u.get("simkl_id"):
                tracker_query_or.append({"simkl_id": str(u["simkl_id"])})
                uids_to_delete.add(str(u["simkl_id"]))
                uids_to_delete.add(f"simkl_{u['simkl_id']}")

        # 2. Also search for any duplicate or legacy user documents sharing the same tracker IDs
        if tracker_query_or:
            duplicate_docs = list(users_collection.find({"$or": tracker_query_or}))
            for d in duplicate_docs:
                if d.get("manifest_token"):
                    cache_tokens.add(str(d["manifest_token"]))
                if d.get("uid"):
                    canonical_uids.add(str(d["uid"]))
                    uids_to_delete.add(str(d["uid"]))
                if d.get("mal_id"):
                    uids_to_delete.add(str(d["mal_id"]))
                if d.get("anilist_id"):
                    uids_to_delete.add(str(d["anilist_id"]))
                    uids_to_delete.add(f"al_{d['anilist_id']}")
                if d.get("simkl_id"):
                    uids_to_delete.add(str(d["simkl_id"]))
                    uids_to_delete.add(f"simkl_{d['simkl_id']}")

        delete_filters = [{"uid": {"$in": list(uids_to_delete)}}]
        if tracker_query_or:
            delete_filters.extend(tracker_query_or)
        if manifest_token:
            delete_filters.append({"manifest_token": str(manifest_token)})

        delete_query = {"$or": delete_filters}
        refresh_tokens = set()
        try:
            grants = users_collection.find(
                {**delete_query, "simkl_refresh_token": {"$regex": "^simkl_rt_"}},
                {"simkl_refresh_token": 1},
            )
            refresh_tokens = {grant.get("simkl_refresh_token") for grant in grants}
        except Exception as error:
            logging.warning("Could not read Simkl grants for revocation: %s", type(error).__name__)
        with ExitStack() as locks:
            lock_accounts(locks, canonical_uids, db)
            if user_doc and has_login(uid, database=db) and not owns_account(user_doc, session.get("playback_auth")):
                await flash("Sign in to your account before deleting it.", "warning")
                return redirect(url_for("ui.configure"))
            users_collection.delete_many(delete_query)
            db.get_collection("kitsu_user_grants").delete_many({"_id": {"$in": sorted(canonical_uids)}})
            clear_accounts(db, canonical_uids)
            schedule_simkl_revocation(*refresh_tokens)

            for del_uid in uids_to_delete:
                db.get_collection("recommendations_cache").delete_many({"$or": [{"uid": str(del_uid)}, {"user_id": str(del_uid)}]})
                db.get_collection("sessions").delete_many({"data.user.uid": str(del_uid)})
            for collection in ("user_watchlist_cache", "user_anime_status_cache", SIMKL_MEMBERSHIP_COLLECTION):
                cache = db.get_collection(collection)
                cache.delete_many({"uid": {"$in": sorted(canonical_uids | cache_tokens)}})
                legacy_aliases = uids_to_delete - canonical_uids - cache_tokens
                if legacy_aliases:
                    cache.delete_many({"uid": {"$in": sorted(legacy_aliases)}, "tracker": {"$ne": "kitsu"}})
            db.get_collection("scrobble_debounce").delete_many({"canonical_uid": {"$in": sorted(uids_to_delete)}})

            for collection in ("player_sessions", "event_jobs", "episode_syncs"):
                db.get_collection(collection).delete_many({"uid": {"$in": sorted(canonical_uids)}})

        session.clear()
        session["account_deleted"] = True
        await flash("User records deleted successfully.", "success")
    except Exception as e:
        logging.error("Failed to delete account for uid=%s: %s", uid, e)
        await flash("Failed to delete user records. Please try again.", "danger")

    return redirect(url_for("ui.index"))

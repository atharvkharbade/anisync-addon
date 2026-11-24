import asyncio
import json
import logging
import sys
from copy import deepcopy
from datetime import UTC, datetime
from secrets import token_hex

from quart import flash, has_request_context, request

from app.lib.addon_url import manifest_url as build_manifest_url
from app.lib.simkl_credentials import SIMKL_V2_GRANT_FIELDS
from app.routes.catalog.sorting import get_allowed_sorts_for_catalog
from app.services.db import invalidate_user_watchlist_cache
from app.services.db import store_user as _db_store_user
from app.services.db.events import clear_user_events
from app.services.db.kitsu_grants import KITSU_CATALOGS, KITSU_PROFILE_FIELDS, get_kitsu_grant
from app.services.progress_sync import tracking_threshold
from app.services.recommendations.slots import (
    LEGACY_LIKED_ID,
    SLOT_IDS,
    expand_slot_ids,
    normalize_slot_settings,
    slot_count,
)

from .validation import check_gemini_api_key_valid


def store_user(user):
    ui_mod = sys.modules.get("app.routes.ui")
    if ui_mod and hasattr(ui_mod, "store_user"):
        return ui_mod.store_user(user)
    return _db_store_user(user)


# Token and profile state that background code (token refresh, auth error counters, profile sync) may
# change while this form request is in flight; the form never edits these, so the full-document save must not roll them back.
_TRACKER_AUTH_FIELDS = tuple(
    f"{p}_{f}"
    for p, fields in (
        ("mal", ("access_token", "refresh_token", "expires_at")),
        ("anilist", ("token", "id")),
        ("simkl", ("access_token",)),
    )
    for f in fields
) + tuple(
    f"{p}_{f}"
    for p in ("mal", "anilist", "simkl")
    for f in ("token_expired", "expired_at", "consecutive_auth_errors", "last_auth_error_at")
) + (
    # Written by the background profile sync that the same configure request starts
    "name", "picture", "mal_picture", "anilist_username", "anilist_picture",
    "simkl_username", "simkl_avatar", "last_profile_sync",
) + KITSU_PROFILE_FIELDS
_SERVER_OWNED_FIELDS = ("last_sync",) + SIMKL_V2_GRANT_FIELDS + tuple(
    f"{tracker}_refresh_lock_{field}"
    for tracker in ("mal", "anilist", "simkl")
    for field in ("until", "owner")
)


def _keep_latest_tracker_auth_state(user: dict) -> None:
    try:
        from app.services.db import users_collection

        fields = _TRACKER_AUTH_FIELDS + _SERVER_OWNED_FIELDS
        latest = users_collection.find_one({"uid": str(user.get("uid"))}, dict.fromkeys(fields, 1))
    except Exception as e:
        logging.warning("Could not re-read tracker auth state before saving settings: %s", e)
        return
    if not latest:
        return
    for field in fields:
        if field in latest:
            user[field] = latest[field]
        else:
            user.pop(field, None)

POSSIBLE_CATS = [
    "anisync_search",
    "mal_watching",
    "mal_plan_to_watch",
    "mal_completed",
    "mal_on_hold",
    "mal_dropped",
    "anilist_watching",
    "anilist_planning",
    "anilist_completed",
    "anilist_paused",
    "anilist_dropped",
    "anilist_repeating",
    "simkl_watching",
    "simkl_plantowatch",
    "simkl_completed",
    "simkl_hold",
    "simkl_dropped",
    *KITSU_CATALOGS,
    "comb_watching",
    "comb_plan_to_watch",
    "comb_completed",
    "comb_paused_on_hold",
    "comb_dropped",
    "anisync_rec",
    "anisync_loved",
    *SLOT_IDS,
    "anisync_spotlight",
    "anisync_schedule",
    "anisync_seasonal",
    "anisync_trending",
    "anisync_top_airing",
    "anisync_highest_rated",
    "anisync_most_popular",
]

_MANIFEST_CATALOG_FIELDS = (
    "catalogs", "catalogs_order", "catalog_configs", "catalog_titles", "catalog_shapes", "catalog_placements",
    "enable_catalogs", "enable_recommendations", "enable_search", "enable_discovery_catalogs",
    "rec_item_slots", "title_language", "hide_nsfw", "combine_watchlists", "mal_enabled",
    "anilist_enabled", "simkl_enabled", "kitsu_enabled",
)


async def handle_configure_form(user: dict, form) -> dict | None:
    """Processes the configure form submission and returns a JSON response if AJAX, or None."""
    uid = user["uid"]
    old_catalogs = deepcopy(tuple(user.get(key) for key in _MANIFEST_CATALOG_FIELDS))
    kitsu_link_id = user.get("kitsu_link_id")
    edit_kitsu = bool(
        kitsu_link_id and form.get("kitsu_prefs_link_id") == kitsu_link_id and get_kitsu_grant(user, {"_id": 1})
    )
    if edit_kitsu and "kitsu_enabled" in form:
        user["kitsu_enabled"] = form.get("kitsu_enabled") == "true"
    if edit_kitsu and "kitsu_sync_progress" in form:
        user["kitsu_sync_progress"] = form.get("kitsu_sync_progress") == "true"

    if "mal_enabled" in form:
        user["mal_enabled"] = form.get("mal_enabled") == "true"
    if "mal_sync_progress" in form:
        user["mal_sync_progress"] = form.get("mal_sync_progress") == "true"
    if "anilist_enabled" in form:
        user["anilist_enabled"] = form.get("anilist_enabled") == "true"
    if "anilist_sync_progress" in form:
        user["anilist_sync_progress"] = form.get("anilist_sync_progress") == "true"
    if "simkl_enabled" in form:
        user["simkl_enabled"] = form.get("simkl_enabled") == "true"
    if "simkl_sync_progress" in form:
        user["simkl_sync_progress"] = form.get("simkl_sync_progress") == "true"
    if "combine_watchlists" in form:
        user["combine_watchlists"] = form.get("combine_watchlists") == "true"
    disable_tracking = False
    previous_consent = user.get("tracking_events_revision")
    if "tracking_events_enabled" in form:
        enabled = form.get("tracking_events_enabled") == "true"
        was_enabled = user.get("tracking_events_enabled") is True
        if enabled != was_enabled:
            user["tracking_events_enabled"] = enabled
            user["tracking_events_revision"] = token_hex(12)
            disable_tracking = not enabled
    if "tracking_events_threshold" in form:
        user["tracking_events_threshold"] = tracking_threshold(form.get("tracking_events_threshold"))
    if "sync_unlisted" in form:
        user["sync_unlisted"] = form.get("sync_unlisted") == "true"
    if "enable_new_episodes_badge" in form:
        user["enable_new_episodes_badge"] = form.get("enable_new_episodes_badge") == "true"
    if "sort_by_new_episodes" in form:
        user["sort_by_new_episodes"] = form.get("sort_by_new_episodes") == "true"
    if "enable_catalogs" in form:
        user["enable_catalogs"] = form.get("enable_catalogs") == "true"
    if "enable_search" in form:
        user["enable_search"] = form.get("enable_search") == "true"
    if "rpdb_in_search" in form:
        user["rpdb_in_search"] = form.get("rpdb_in_search") == "true"
    if "show_filler_tags" in form:
        user["show_filler_tags"] = form.get("show_filler_tags") == "true"
    if "hide_nsfw" in form:
        user["hide_nsfw"] = form.get("hide_nsfw") == "true"
    if "show_watched_tags" in form:
        user["show_watched_tags"] = form.get("show_watched_tags") == "true"
    if "show_tracking_in_synopsis" in form:
        user["show_tracking_in_synopsis"] = form.get("show_tracking_in_synopsis") == "true"
    if "show_airing_in_synopsis" in form:
        user["show_airing_in_synopsis"] = form.get("show_airing_in_synopsis") == "true"

    if "title_language" in form:
        user["title_language"] = form.get("title_language", "english")

    if "metadata_language" in form:
        from app.lib.languages import normalize_metadata_language

        user["metadata_language"] = normalize_metadata_language(form.get("metadata_language"))

    if "metadata_provider" in form:
        prov = (form.get("metadata_provider") or "kitsu").strip().lower()
        user["metadata_provider"] = prov if prov in ("kitsu", "anilist", "mal", "tvdb", "custom") else "kitsu"

    if "meta_synopsis_provider" in form:
        prov = (form.get("meta_synopsis_provider") or "kitsu").strip().lower()
        user["meta_synopsis_provider"] = prov if prov in ("kitsu", "anilist", "mal", "tvdb") else "kitsu"

    if "meta_episodes_provider" in form:
        prov = (form.get("meta_episodes_provider") or "anizp").strip().lower()
        user["meta_episodes_provider"] = prov if prov in ("anizp", "kitsu", "mal", "tvdb") else "anizp"

    if "meta_poster_provider" in form:
        prov = (form.get("meta_poster_provider") or "anilist").strip().lower()
        user["meta_poster_provider"] = prov if prov in ("anilist", "kitsu", "mal", "tvdb") else "anilist"

    if "meta_backdrop_provider" in form:
        from app.lib.meta_providers import normalize_backdrop_pref
        user["meta_backdrop_provider"] = normalize_backdrop_pref(form.get("meta_backdrop_provider"))

    if "meta_artwork_provider" in form:
        user["meta_artwork_provider"] = form.get("meta_artwork_provider", "anilist").lower()

    if "meta_airing_provider" in form:
        user["meta_airing_provider"] = form.get("meta_airing_provider", "anilist").lower()

    if "rec_item_slots" in form and not user.get("is_guest"):
        user["rec_item_slots"] = slot_count(form.get("rec_item_slots"))

    # Save visible catalogs selection list in custom sorted order
    if "sorted_catalogs" in form:
        sorted_input = form.get("sorted_catalogs") or ""
        raw_order = [x.strip() for x in sorted_input.split(",") if x.strip()]
        sorted_ids = expand_slot_ids(raw_order, SLOT_IDS)
        legacy_enabled = LEGACY_LIKED_ID in raw_order and bool(form.get("cat_anisync_liked"))
        user.update(normalize_slot_settings(user, for_configure=True))

        def checked(cat):
            if cat in SLOT_IDS and cat not in raw_order:
                if LEGACY_LIKED_ID in raw_order:
                    return legacy_enabled
                return cat in (user.get("catalogs") or [])
            return bool(form.get(f"cat_{cat}"))

        possible_cats = POSSIBLE_CATS if edit_kitsu else [cat for cat in POSSIBLE_CATS if cat not in KITSU_CATALOGS]
        old_order = user.get("catalogs_order") or []
        user["catalogs_order"] = [cat for cat in sorted_ids if cat in possible_cats]
        for cat in possible_cats:
            if cat not in user["catalogs_order"]:
                user["catalogs_order"].append(cat)

        enabled_list = []
        if not edit_kitsu:
            for position, cat in enumerate(old_order):
                if cat in KITSU_CATALOGS:
                    user["catalogs_order"].insert(position, cat)

        for cat in sorted_ids:
            if cat in possible_cats and checked(cat):
                enabled_list.append(cat)

        for cat in possible_cats:
            if cat not in enabled_list and checked(cat):
                enabled_list.append(cat)

        if not edit_kitsu:
            for position, cat in enumerate(user.get("catalogs") or []):
                if cat in KITSU_CATALOGS:
                    enabled_list.insert(position, cat)
        user["catalogs"] = enabled_list
        if "cat_anisync_search" in form:
            user["enable_search"] = "anisync_search" in enabled_list

        # Save per-catalog custom configurations
        catalog_configs = user.get("catalog_configs", {}) or {}

        raw_configs_str = form.get("catalog_configs")
        if raw_configs_str:
            try:
                parsed_configs = json.loads(raw_configs_str)
                if isinstance(parsed_configs, dict):
                    for cat_id, cfg in parsed_configs.items():
                        if not isinstance(cfg, dict) or (cat_id in KITSU_CATALOGS and not edit_kitsu):
                            continue
                        if cat_id not in catalog_configs:
                            catalog_configs[cat_id] = {}
                        catalog_configs[cat_id].update(cfg)

                        if "shape" in cfg and cfg["shape"] in ["poster", "landscape"]:
                            catalog_configs[cat_id]["shape"] = cfg["shape"]
                        if cat_id in SLOT_IDS:
                            catalog_configs[cat_id].pop("title", None)
                        elif "title" in cfg:
                            title_val = str(cfg["title"]).strip()
                            if title_val:
                                catalog_configs[cat_id]["title"] = title_val
                            else:
                                catalog_configs[cat_id].pop("title", None)
                        if "placement" in cfg and cfg["placement"] in ["all", "discover_only"]:
                            catalog_configs[cat_id]["placement"] = cfg["placement"]
                        if "poster_art" in cfg:
                            art_val = cfg.get("poster_art")
                            if art_val is False or art_val == "false" or art_val == "off":
                                catalog_configs[cat_id]["poster_art"] = False
                            else:
                                catalog_configs[cat_id].pop("poster_art", None)

                        if "sort_by" in cfg:
                            sort_by = cfg.get("sort_by", "default")
                            sort_order = cfg.get("sort_order", "desc")
                            allowed = get_allowed_sorts_for_catalog(cat_id)
                            if sort_by != "default" and sort_by in allowed:
                                catalog_configs[cat_id]["sort_by"] = sort_by
                                catalog_configs[cat_id]["sort_order"] = sort_order
                            else:
                                catalog_configs[cat_id].pop("sort_by", None)
                                catalog_configs[cat_id].pop("sort_order", None)
                        if "shuffle" in cfg:
                            catalog_configs[cat_id]["shuffle"] = bool(cfg["shuffle"])
                        if "dubbed" in cfg:
                            catalog_configs[cat_id]["dubbed"] = bool(cfg["dubbed"])
                        if "audio" in cfg:
                            catalog_configs[cat_id]["audio"] = "dubbed" if cfg.get("audio") == "dubbed" else "all"
                        if "dub_language" in cfg:
                            lang_val = str(cfg.get("dub_language", "")).strip().lower()
                            if lang_val in ["english", "spanish", "german", "french", "italian", "portuguese"]:
                                catalog_configs[cat_id]["dub_language"] = lang_val
                            else:
                                catalog_configs[cat_id].pop("dub_language", None)
            except Exception as e:
                logging.error("Failed to parse catalog_configs: %s", e)

        for cat in POSSIBLE_CATS:
            shape_val = form.get(f"shape_{cat}")
            if shape_val:
                val = shape_val.strip().lower()
                if val in ["landscape", "poster"]:
                    if cat not in catalog_configs:
                        catalog_configs[cat] = {}
                    catalog_configs[cat]["shape"] = val

        user["catalog_configs"] = catalog_configs
        user["rec_slots_migrated"] = True

    if "enable_recommendations" in form:
        user["enable_recommendations"] = form.get("enable_recommendations") == "true"
    if "recommendations_filter_watched" in form:
        user["recommendations_filter_watched"] = form.get("recommendations_filter_watched") == "true"
    if "enable_ai_recommendations" in form:
        user["enable_ai_recommendations"] = form.get("enable_ai_recommendations") in ("true", "on", "1")
    if "enable_discovery_catalogs" in form:
        user["enable_discovery_catalogs"] = form.get("enable_discovery_catalogs") == "true"
    if "enable_dubbed_catalogs" in form:
        user["enable_dubbed_catalogs"] = form.get("enable_dubbed_catalogs") == "true"
    if "dubbed_language" in form:
        from app.services.dub_service import normalize_dub_language

        user["dubbed_language"] = normalize_dub_language(form.get("dubbed_language"))

    if "poster_provider" in form:
        user["poster_provider"] = form.get("poster_provider", "none").strip()
    if "badge_style" in form:
        user["badge_style"] = form.get("badge_style", "modern").strip()
    if "top_poster_key" in form:
        user["top_poster_key"] = form.get("top_poster_key", "").strip()
    if "custom_poster_pattern" in form:
        user["custom_poster_pattern"] = form.get("custom_poster_pattern", "").strip()

    rpdb_task = None
    gemini_task = None
    top_poster_task = None
    fanart_task = None
    deepseek_task = None
    rpdb_key = user.get("rpdb_api_key", "")
    gemini_key = user.get("gemini_api_key", "")
    deepseek_key = user.get("deepseek_api_key", "")
    fanart_key = user.get("fanart_personal_key", "")

    if "ai_provider" in form:
        ai_prov = (form.get("ai_provider") or "gemini").strip().lower()
        user["ai_provider"] = ai_prov if ai_prov in ("gemini", "deepseek") else "gemini"

    if "rpdb_api_key" in form:
        rpdb_key = form.get("rpdb_api_key", "").strip()
        user["rpdb_api_key"] = rpdb_key
        if rpdb_key:
            from app.services.poster import validate_rpdb_api_key

            rpdb_task = validate_rpdb_api_key(rpdb_key)
        else:
            user["rpdb_key_valid"] = False
            user["rpdb_key_last_checked"] = None

    if "top_poster_key" in form:
        top_key = form.get("top_poster_key", "").strip()
        user["top_poster_key"] = top_key
        if top_key:
            from app.services.poster import validate_top_poster_api_key

            top_poster_task = validate_top_poster_api_key(top_key)
        else:
            user["top_key_valid"] = False

    ai_recs_active = user.get(
        "enable_ai_recommendations",
        True if (gemini_key or deepseek_key) else False,
    )

    if "gemini_api_key" in form:
        gemini_key = form.get("gemini_api_key", "").strip()
        user["gemini_api_key"] = gemini_key
        if gemini_key and ai_recs_active:
            gemini_task = check_gemini_api_key_valid(gemini_key)
        elif not gemini_key:
            user["gemini_key_valid"] = False

    if "deepseek_api_key" in form:
        deepseek_key = form.get("deepseek_api_key", "").strip()
        user["deepseek_api_key"] = deepseek_key
        if deepseek_key and ai_recs_active:
            from .validation import check_deepseek_api_key_valid

            deepseek_task = check_deepseek_api_key_valid(deepseek_key)
        elif not deepseek_key:
            user["deepseek_key_valid"] = False

    if "fanart_personal_key" in form:
        fanart_key = form.get("fanart_personal_key", "").strip()
        user["fanart_personal_key"] = fanart_key
        if fanart_key:
            from .validation import check_fanart_api_key_valid

            fanart_task = check_fanart_api_key_valid(fanart_key)
        else:
            user["fanart_key_valid"] = False

    if rpdb_task or gemini_task or deepseek_task or top_poster_task or fanart_task:
        tasks = []
        if rpdb_task:
            tasks.append(rpdb_task)
        if top_poster_task:
            tasks.append(top_poster_task)
        if gemini_task:
            tasks.append(gemini_task)
        if deepseek_task:
            tasks.append(deepseek_task)
        if fanart_task:
            tasks.append(fanart_task)

        results = await asyncio.gather(*tasks)

        idx = 0
        if rpdb_task:
            rpdb_valid = results[idx]
            user["rpdb_key_valid"] = rpdb_valid
            user["rpdb_key_last_checked"] = datetime.now(UTC).replace(tzinfo=None)
            idx += 1
        if top_poster_task:
            top_valid = results[idx]
            user["top_key_valid"] = top_valid
            idx += 1
        if gemini_task:
            gemini_valid = results[idx][0]
            user["gemini_key_valid"] = gemini_valid
            idx += 1
        if deepseek_task:
            deepseek_res = results[idx]
            user["deepseek_key_valid"] = deepseek_res[0] if isinstance(deepseek_res, (list, tuple)) else bool(deepseek_res)
            idx += 1
        if fanart_task:
            fanart_res = results[idx]
            user["fanart_key_valid"] = fanart_res[0] if isinstance(fanart_res, (list, tuple)) else bool(fanart_res)

    if "rec_excluded_movie_genres" in form:
        user["rec_excluded_movie_genres"] = form.getlist("rec_excluded_movie_genres")
    if "rec_excluded_series_genres" in form:
        user["rec_excluded_series_genres"] = form.getlist("rec_excluded_series_genres")

    migrated = False
    if not user.get("manifest_token") or user.get("allow_legacy_uid", True):
        import secrets
        user["manifest_token"] = user.get("manifest_token") or secrets.token_urlsafe(16)
        user["allow_legacy_uid"] = False
        migrated = True

    _keep_latest_tracker_auth_state(user)
    # TODO(phase-6): Use field updates. A concurrent write after this re-read can still be lost in replace_one.
    saved = store_user(user)
    if saved and not user.get("is_guest") and old_catalogs != tuple(user.get(key) for key in _MANIFEST_CATALOG_FIELDS):
        from app.services.stremio_catalog_push import request_push

        request_push(str(uid))
    if disable_tracking and saved:
        await asyncio.to_thread(clear_user_events, str(uid), previous_consent)
    invalidate_user_watchlist_cache(uid)

    from config import Config
    token_or_uid = user.get("manifest_token") or uid
    manifest_url = build_manifest_url(user)
    manifest_magnet = f"stremio://{Config.REDIRECT_URL}/{token_or_uid}/manifest.json"

    if "enable_recommendations" in form and user["enable_recommendations"]:
        from app.services.recommendations import trigger_recommendation_update_background

        trigger_recommendation_update_background(uid, force=True)

    current_poster_provider = user.get("poster_provider", "none")
    top_key = user.get("top_poster_key", "")
    validation_failed_msg = []
    if current_poster_provider == "rpdb" and rpdb_key and not user.get("rpdb_key_valid", False):
        validation_failed_msg.append("Invalid RPDB API key")
    if current_poster_provider == "top_poster" and top_key and not user.get("top_key_valid", False):
        validation_failed_msg.append("Invalid TOP Posters API key")
    if user.get("enable_recommendations") and ai_recs_active:
        active_ai = (user.get("ai_provider") or "gemini").lower()
        if active_ai == "deepseek" and deepseek_key and not user.get("deepseek_key_valid", False):
            validation_failed_msg.append("Invalid DeepSeek API key")
        elif active_ai == "gemini" and gemini_key and not user.get("gemini_key_valid", False):
            validation_failed_msg.append("Invalid Gemini API key")
    if user.get("meta_backdrop_provider") == "fanarttv" and fanart_key and not user.get("fanart_key_valid", False):
        validation_failed_msg.append("Invalid Fanart.tv API key")

    is_json = False
    if has_request_context():
        is_json = request.headers.get("Accept") == "application/json" or request.headers.get("X-Requested-With") == "XMLHttpRequest"

    success_msg = (
        "Your addon URL has changed for security. Click <strong class=\"text-white fw-bold\">Direct Install</strong> to re-add it in your app!"
        if migrated
        else "Preferences saved successfully!"
    )

    if validation_failed_msg:
        msg_str = " & ".join(validation_failed_msg)
        if is_json:
            return {
                "status": "warning",
                "message": f"Preferences saved, but: {msg_str}",
                "migrated": migrated,
                "manifest_token": user.get("manifest_token") or uid,
                "manifest_url": manifest_url,
                "manifest_magnet": manifest_magnet,
                "rpdb_valid": user.get("rpdb_key_valid", False),
                "top_valid": user.get("top_key_valid", False),
                "gemini_valid": user.get("gemini_key_valid", False),
            }
        if has_request_context():
            await flash(f"Preferences saved, but: {msg_str}", "warning")
    else:
        if is_json:
            return {
                "status": "success",
                "message": success_msg,
                "migrated": migrated,
                "manifest_token": user.get("manifest_token") or uid,
                "manifest_url": manifest_url,
                "manifest_magnet": manifest_magnet,
                "rpdb_valid": user.get("rpdb_key_valid", False),
                "top_valid": user.get("top_key_valid", False),
                "gemini_valid": user.get("gemini_key_valid", False),
            }
        if has_request_context():
            await flash(success_msg, "success")

    return None

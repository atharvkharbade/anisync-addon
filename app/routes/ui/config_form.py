import asyncio
import json
from copy import deepcopy
from datetime import UTC, datetime
from secrets import token_hex, token_urlsafe

from pymongo.errors import PyMongoError
from quart import flash, has_request_context, redirect, request, session, url_for

from app.lib.addon_url import manifest_url as build_manifest_url
from app.lib.anilist_vocab import ANILIST_GENRE_SET, ANILIST_TAG_SET
from app.lib.art_patterns import ART_PATTERN_FIELDS, is_safe_poster_key, validate_art_pattern
from app.lib.catalog_defaults import DISCOVERY_CATALOG_IDS
from app.lib.log import get_logger
from app.routes.catalog.sorting import get_allowed_sorts_for_catalog
from app.services.db import invalidate_user_watchlist_cache, users_collection
from app.services.db.events import clear_user_events
from app.services.db.kitsu_grants import KITSU_CATALOGS, get_kitsu_grant
from app.services.db.playback_grants import LinkConflict, account_lock
from app.services.db.users import observed_user_fields, user_document_selector
from app.services.progress_sync import tracking_threshold
from app.services.recommendations.cache import recommendation_signature
from app.services.recommendations.slots import (
    LEGACY_LIKED_ID,
    SLOT_IDS,
    expand_slot_ids,
    normalize_slot_settings,
    slot_count,
)
from app.services.recommendations.themes import (
    LEGACY_THEME_ID,
    THEME_IDS,
    expand_theme_ids,
    normalize_theme_settings,
    prune_theme_map,
    theme_count,
)
from app.services.secret_fields import UnreadableSecret
from app.services.show_details import normalize_cast_source
from app.services.spoiler_protection import normalize_spoiler_protection
from app.services.tmdb import normalize_content_region

from .validation import check_gemini_api_key_valid

logger = get_logger("http")


POSSIBLE_CATS = [
    "anisync_search",
    "comb_watching",
    "comb_plan_to_watch",
    "comb_completed",
    "comb_paused_on_hold",
    "comb_dropped",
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
    "anilist_favourites",
    "simkl_watching",
    "simkl_plantowatch",
    "simkl_completed",
    "simkl_hold",
    "simkl_dropped",
    *KITSU_CATALOGS,
    "anisync_rec",
    "anisync_loved",
    *SLOT_IDS,
    *THEME_IDS,
    *DISCOVERY_CATALOG_IDS,
]

_MANIFEST_CATALOG_FIELDS = (
    "catalogs", "catalogs_order", "catalog_configs", "catalog_titles", "catalog_shapes", "catalog_placements",
    "enable_catalogs", "enable_recommendations", "enable_search", "enable_discovery_catalogs",
    "rec_item_slots", "rec_theme_rows", "title_language", "hide_nsfw", "combine_watchlists", "mal_enabled",
    "anilist_enabled", "simkl_enabled", "kitsu_enabled", "anilist_custom_lists", "custom_catalogs", "catalog_only",
)

_PREFERENCE_FIELDS = (
    "kitsu_enabled", "kitsu_sync_progress", "mal_enabled", "mal_sync_progress", "anilist_enabled",
    "anilist_sync_progress", "simkl_enabled", "simkl_sync_progress", "combine_watchlists",
    "tracking_events_enabled", "tracking_events_revision", "tracking_events_threshold", "sync_unlisted", "rewatch_completed",
    "enable_new_episodes_badge", "sort_by_new_episodes", "enable_catalogs", "enable_search", "rpdb_in_search",
    "skip_filler_episodes", "skip_mixed_episodes", "skip_recap_episodes",
    "show_filler_tags", "show_recap_tags", "hide_nsfw", "show_watched_tags", "show_tracking_in_synopsis", "show_airing_in_synopsis",
    "hide_unreleased_series_catalogs", "hide_unreleased_series_search",
    "hide_unreleased_movies_catalogs", "hide_unreleased_movies_search", "content_region",
    "spoiler_protection",
    "excluded_genres", "excluded_tags", "excluded_keywords",
    "title_language", "metadata_language", "metadata_provider", "meta_synopsis_provider", "meta_episodes_provider",
    "meta_poster_provider", "meta_backdrop_provider", "artwork_sources_independent", "meta_artwork_provider",
    "meta_airing_provider", "cast_source",
    "rec_item_slots", "rec_theme_rows", "enable_recommendations", "recommendations_filter_watched",
    "enable_ai_recommendations",
    "enable_discovery_catalogs", "discover_source", "enable_dubbed_catalogs", "dubbed_language", "poster_provider", "badge_style",
    "top_poster_key", "custom_poster_pattern", *ART_PATTERN_FIELDS, "ai_provider", "rpdb_api_key", "rpdb_key_valid",
    "rpdb_key_last_checked", "top_key_valid", "gemini_api_key", "gemini_key_valid",
    "deepseek_api_key", "deepseek_key_valid", "fanart_personal_key", "fanart_key_valid",
    "rec_excluded_movie_genres", "rec_excluded_series_genres", "manifest_token", "allow_legacy_uid",
    "custom_catalogs", "mdblist_api_key", "catalog_only",
)


def _manifest_signature(user: dict) -> tuple:
    """The saved values that shape the manifest. A missing catalog_only is off, so the first save
    after it was added doesn't count as a change."""
    return tuple(
        bool(user.get(key)) if key == "catalog_only" else user.get(key) for key in _MANIFEST_CATALOG_FIELDS
    )


def possible_cats_for_user(user: dict) -> list[str]:
    cats = list(POSSIBLE_CATS)
    for entry in user.get("anilist_custom_lists") or []:
        if isinstance(entry, dict) and entry.get("key"):
            cid = f"anilist_custom_{entry['key']}"
            if cid not in cats:
                cats.append(cid)
    if not user.get("is_guest"):
        for entry in user.get("custom_catalogs") or []:
            if isinstance(entry, dict) and isinstance(entry.get("id"), str) and entry["id"].startswith("anisync_custom_"):
                if entry["id"] not in cats:
                    cats.append(entry["id"])
    return cats


_KEY_VALIDITY_FIELDS = {
    "rpdb_api_key": ("rpdb_key_valid", "rpdb_key_last_checked"),
    "top_poster_key": ("top_key_valid",),
    "gemini_api_key": ("gemini_key_valid",),
    "deepseek_api_key": ("deepseek_key_valid",),
    "fanart_personal_key": ("fanart_key_valid",),
}
_CLEARABLE_FIELDS = (*_KEY_VALIDITY_FIELDS, "custom_poster_pattern", *ART_PATTERN_FIELDS, "mdblist_api_key")
_CATALOG_FIELDS = (
    "preserve_watchlist_rows",
    "catalogs", "catalogs_order", "catalog_configs", "rec_slots_migrated", "rec_item_slots", "rec_theme_rows", "enable_search",
)


def _apply_catalog_config(catalog_id, config, posted):
    if posted.get("shape") in ("poster", "landscape"):
        config["shape"] = posted["shape"]
    if catalog_id in (*SLOT_IDS, *THEME_IDS, LEGACY_LIKED_ID, LEGACY_THEME_ID):
        config.pop("title", None)
    elif "title" in posted and isinstance(posted["title"], str):
        title = posted["title"].strip()
        if title:
            config["title"] = title
        else:
            config.pop("title", None)
    if posted.get("placement") == "discover_only":
        config["placement"] = "discover_only"
    else:
        config.pop("placement", None)
    if posted.get("poster_art") in (False, "false", "off"):
        config["poster_art"] = False
    else:
        config.pop("poster_art", None)
    sort_by = posted.get("sort_by")
    if sort_by and sort_by != "default" and sort_by in get_allowed_sorts_for_catalog(catalog_id):
        config["sort_by"] = sort_by
        config["sort_order"] = "asc" if posted.get("sort_order") == "asc" else "desc"
    else:
        config.pop("sort_by", None)
        config.pop("sort_order", None)
    for flag in ("shuffle", "dubbed"):
        if isinstance(posted.get(flag), bool):
            config[flag] = posted[flag]
    if posted.get("audio") in ("dubbed", "all"):
        config["audio"] = posted["audio"]
    if "dub_language" in posted and isinstance(posted["dub_language"], str):
        language = posted["dub_language"].strip().lower()
        if language in ("english", "spanish", "german", "french", "italian", "portuguese"):
            config["dub_language"] = language
        else:
            config.pop("dub_language", None)


def _catalog_form_changes(user, form, edit_kitsu, *, new_themes=()):
    normalized = normalize_theme_settings(normalize_slot_settings(user, for_configure=True), for_configure=True)
    raw_order = [part.strip() for part in (form.get("sorted_catalogs") or "").split(",") if part.strip()]
    possible = [cat for cat in possible_cats_for_user(user) if edit_kitsu or cat not in KITSU_CATALOGS]
    submitted = [
        cat for cat in expand_theme_ids(expand_slot_ids(raw_order, SLOT_IDS), THEME_IDS)
        if cat in possible
    ]
    submitted.extend(cat for cat in possible if cat not in submitted and f"cat_{cat}" in form)
    enabled = [
        cat for cat in submitted
        if (cat in SLOT_IDS and LEGACY_LIKED_ID in raw_order and cat not in raw_order and form.get("cat_anisync_liked"))
        or (cat in THEME_IDS and LEGACY_THEME_ID in raw_order and cat not in raw_order and form.get("cat_anisync_theme"))
        or form.get(f"cat_{cat}")
    ]
    # An unchecked row in the submitted order is an explicit choice.
    enabled.extend(catalog for catalog in new_themes if catalog not in submitted)
    order = list(submitted)
    for old, new in ((normalized.get("catalogs"), enabled), (normalized.get("catalogs_order"), order)):
        # Rows omitted from the editor can belong to another tracker or a newer client.
        for index, catalog_id in enumerate(old or []):
            if catalog_id not in submitted and catalog_id not in new:
                new.insert(index, catalog_id)
    order.extend(cat for cat in possible if cat not in order)

    configs = deepcopy(normalized["catalog_configs"])
    try:
        posted = json.loads(form.get("catalog_configs") or "{}")
    except (ValueError, TypeError):
        posted = {}
    if isinstance(posted, dict) and isinstance(posted.get(LEGACY_LIKED_ID), dict):
        # The fixed-name row stands in for every slot, so its settings are theirs.
        for slot in SLOT_IDS:
            posted.setdefault(slot, posted[LEGACY_LIKED_ID])
    if isinstance(posted, dict) and isinstance(posted.get(LEGACY_THEME_ID), dict):
        # The fixed-name row stands in for every theme slot, so its settings are theirs.
        for theme in THEME_IDS:
            posted.setdefault(theme, posted[LEGACY_THEME_ID])
    if isinstance(posted, dict):
        for catalog_id, prefs in posted.items():
            if catalog_id in possible and isinstance(prefs, dict):
                existing = configs.get(catalog_id)
                config = existing.copy() if isinstance(existing, dict) else {}
                _apply_catalog_config(catalog_id, config, prefs)
                if config or isinstance(existing, dict):
                    configs[catalog_id] = config
    for catalog_id in possible:
        shape = (form.get(f"shape_{catalog_id}") or "").strip().lower()
        if shape in ("landscape", "poster"):
            if not isinstance(configs.get(catalog_id), dict):
                configs[catalog_id] = {}
            configs[catalog_id]["shape"] = shape

    change = {
        "catalogs": enabled,
        "catalogs_order": order,
        "catalog_configs": configs,
        "rec_slots_migrated": True,
        "rec_item_slots": normalized["rec_item_slots"],
    }
    if form.get("preserve_watchlist_rows") == "1":
        change["preserve_watchlist_rows"] = True
    if "cat_anisync_search" in form:
        change["enable_search"] = "anisync_search" in enabled
    return _prune_imported_catalog_settings(change, user)


def _prune_imported_catalog_settings(values, user):
    valid_ids = {
        entry["id"] for entry in user.get("custom_catalogs") or []
        if isinstance(entry, dict) and isinstance(entry.get("id"), str)
    }

    def keep(catalog_id):
        return not catalog_id.startswith("anisync_custom_") or catalog_id in valid_ids

    for field in ("catalogs", "catalogs_order"):
        if values.get(field) is not None:
            values[field] = [catalog_id for catalog_id in values[field] if keep(catalog_id)]
    if isinstance(values.get("catalog_configs"), dict):
        values["catalog_configs"] = {key: value for key, value in values["catalog_configs"].items() if keep(key)}
    return values


def _merge_catalog_configs(current, original, desired):
    merged = deepcopy(current or {})
    for catalog_id, prefs in desired.items():
        prior = original.get(catalog_id)
        if prefs == prior or not isinstance(prefs, dict):
            continue
        prior = prior if isinstance(prior, dict) else {}
        latest = merged.get(catalog_id)
        latest = latest.copy() if isinstance(latest, dict) else {}
        for field, value in prefs.items():
            if field not in prior or prior[field] != value:
                latest[field] = value
        for field in prior.keys() - prefs.keys():
            latest.pop(field, None)
        merged[catalog_id] = latest
    return merged


def _save_preferences(original, draft, form, edit_kitsu, migrated):
    identity = user_document_selector(original)
    set_fields = {
        field: draft[field] for field in _PREFERENCE_FIELDS
        if field in draft and (field not in original or original[field] != draft[field])
    }
    unset_fields = {
        field: "" for field in _CLEARABLE_FIELDS
        if field in form and draft.get(field) == "" and (field in original or field in set_fields)
        # A key that can't be read shows as an empty box: only a new key replaces it.
        and not isinstance(original.get(field), UnreadableSecret)
    }
    if "rpdb_api_key" in form and not draft.get("rpdb_api_key"):
        set_fields.pop("rpdb_key_last_checked", None)
        if "rpdb_key_last_checked" in original:
            unset_fields["rpdb_key_last_checked"] = ""
    for field in unset_fields:
        set_fields.pop(field, None)
    expected = []
    if "custom_catalogs_json" in form or "mdblist_api_key" in form:
        expected.extend(("custom_catalogs", "mdblist_api_key"))
    if migrated:
        expected.extend(("manifest_token", "allow_legacy_uid"))
    if "tracking_events_enabled" in form:
        expected.extend(("tracking_events_enabled", "tracking_events_revision"))
    theme_changed = "rec_theme_rows" in set_fields
    old_count = 0 if "rec_theme_rows" not in original else theme_count(original.get("rec_theme_rows"))
    new_themes = THEME_IDS[old_count:theme_count(draft.get("rec_theme_rows"))] if theme_changed else ()
    if theme_changed:
        expected.append("rec_theme_rows")
    if edit_kitsu and ("sorted_catalogs" in form or any(field in form for field in ("kitsu_enabled", "kitsu_sync_progress"))):
        expected.append("kitsu_link_id")
    for key, validity_fields in _KEY_VALIDITY_FIELDS.items():
        if key in set_fields or key in unset_fields or any(f in set_fields for f in validity_fields):
            expected.append(key)
    protected = observed_user_fields(original, expected)

    catalog_change = (
        _catalog_form_changes(draft, form, edit_kitsu, new_themes=new_themes) if "sorted_catalogs" in form else None
    )
    current = original
    for _ in range(3):
        selector = {**identity, **protected}
        values = dict(set_fields)
        if catalog_change is not None:
            if current is original:
                catalog_values = catalog_change
            else:
                catalog_values = _catalog_form_changes({**current, **set_fields}, form, edit_kitsu, new_themes=new_themes)
                if original.get("catalogs") is not None and current.get("catalogs") is not None:
                    prior = set(expand_theme_ids(expand_slot_ids(original["catalogs"], SLOT_IDS), THEME_IDS))
                    latest = expand_theme_ids(expand_slot_ids(current["catalogs"], SLOT_IDS), THEME_IDS)
                    submitted = set(catalog_change["catalogs"])
                    selected = (set(latest) - (prior - submitted)) | (submitted - prior)
                    catalog_values["catalogs"] = [
                        cat for cat in dict.fromkeys([*catalog_values["catalogs_order"], *latest]) if cat in selected
                    ]
                catalog_values["catalog_configs"] = _merge_catalog_configs(
                    current.get("catalog_configs"), original.get("catalog_configs") or {}, catalog_change["catalog_configs"]
                )
            if "custom_catalogs_json" in form:
                _prune_imported_catalog_settings(catalog_values, draft)
            values.update({key: value for key, value in catalog_values.items() if key not in current or current[key] != value})
            selector.update(observed_user_fields(current, _CATALOG_FIELDS))
        elif new_themes:
            values["catalogs_order"] = list(dict.fromkeys([
                *(current.get("catalogs_order") or current.get("catalogs") or []), *new_themes,
            ]))
            if current.get("catalogs") is not None:
                values["catalogs"] = list(dict.fromkeys([*current["catalogs"], *new_themes]))
            selector.update(observed_user_fields(current, _CATALOG_FIELDS))
        if catalog_change is None and "custom_catalogs" in set_fields:
            old_ids = {
                entry["id"] for entry in original.get("custom_catalogs") or []
                if isinstance(entry, dict) and isinstance(entry.get("id"), str)
            }
            added = [entry["id"] for entry in draft["custom_catalogs"] if entry["id"] not in old_ids]
            previous_order = values.get("catalogs_order") or current.get("catalogs_order") or current.get("catalogs") or []
            values["catalogs_order"] = list(dict.fromkeys([*previous_order, *added]))
            values["catalogs"] = None if current.get("catalogs") is None else list(dict.fromkeys([
                *(values.get("catalogs") or current["catalogs"]), *added,
            ]))
            values["catalog_configs"] = current.get("catalog_configs") or {}
            _prune_imported_catalog_settings(values, draft)
            selector.update(observed_user_fields(current, _CATALOG_FIELDS))
        update = {}
        if values:
            update["$set"] = values
        if unset_fields:
            update["$unset"] = unset_fields
        if not update:
            saved = users_collection.find_one(selector)
            if saved is not None:
                return saved, 200
        else:
            result = users_collection.update_one(selector, update)
            if not result.acknowledged:
                return None, 503
            if result.matched_count:
                saved = users_collection.find_one(identity)
                return (saved, 200) if saved is not None else (None, 401)

        current = users_collection.find_one(identity)
        if current is None:
            return None, 401
        if (catalog_change is None and not new_themes) or observed_user_fields(current, expected) != protected:
            return None, 409
    return None, 409


async def _art_validation_error(exc: ValueError):
    if not has_request_context() or _wants_json():
        return {"status": "error", "message": str(exc)}, 400
    await flash(str(exc), "danger")
    return redirect(url_for("ui.configure"))


async def handle_configure_form(loaded_user: dict, form):
    """Processes the configure form submission and returns a JSON response if AJAX, or None."""
    user = loaded_user.copy()
    uid = user["uid"]
    for field in ART_PATTERN_FIELDS:
        if field in form:
            try:
                user[field] = validate_art_pattern(field, form.get(field, ""))
            except ValueError as exc:
                return await _art_validation_error(exc)
    temp_id_map = {}
    previous_mdb_key = user.get("mdblist_api_key") or ""
    old_catalogs = _manifest_signature(loaded_user)
    old_rec_signature = recommendation_signature(loaded_user)
    recs_were_on = bool(loaded_user.get("enable_recommendations"))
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
    if "tracking_events_enabled" in form and not user.get("is_guest"):
        from app.services.db.events import tracking_events_enabled

        enabled = form.get("tracking_events_enabled") == "true"
        was_enabled = tracking_events_enabled(user)
        if enabled != was_enabled or "tracking_events_enabled" not in user:
            user["tracking_events_enabled"] = enabled
            if enabled != was_enabled or not user.get("tracking_events_revision"):
                user["tracking_events_revision"] = token_hex(12)
            disable_tracking = not enabled and was_enabled
    if "tracking_events_threshold" in form and not user.get("is_guest"):
        user["tracking_events_threshold"] = tracking_threshold(form.get("tracking_events_threshold"))
    if "sync_unlisted" in form:
        user["sync_unlisted"] = form.get("sync_unlisted") == "true"
    if "rewatch_completed" in form:
        user["rewatch_completed"] = form.get("rewatch_completed") == "true"
    if "enable_new_episodes_badge" in form:
        user["enable_new_episodes_badge"] = form.get("enable_new_episodes_badge") == "true"
    if "sort_by_new_episodes" in form:
        user["sort_by_new_episodes"] = form.get("sort_by_new_episodes") == "true"
    if "enable_catalogs" in form:
        user["enable_catalogs"] = form.get("enable_catalogs") == "true"
    if "enable_search" in form:
        user["enable_search"] = form.get("enable_search") == "true"
    if "catalog_only" in form:
        user["catalog_only"] = form.get("catalog_only") == "true"
    if "rpdb_in_search" in form:
        user["rpdb_in_search"] = form.get("rpdb_in_search") == "true"
    if "show_filler_tags" in form:
        user["show_filler_tags"] = form.get("show_filler_tags") == "true"
    if "hide_unreleased_series_catalogs" in form:
        user["hide_unreleased_series_catalogs"] = form.get("hide_unreleased_series_catalogs") == "true"
    if "hide_unreleased_series_search" in form:
        user["hide_unreleased_series_search"] = form.get("hide_unreleased_series_search") == "true"
    if "hide_unreleased_movies_catalogs" in form:
        user["hide_unreleased_movies_catalogs"] = form.get("hide_unreleased_movies_catalogs") == "true"
    if "hide_unreleased_movies_search" in form:
        user["hide_unreleased_movies_search"] = form.get("hide_unreleased_movies_search") == "true"
    if "spoiler_protection" in form:
        user["spoiler_protection"] = normalize_spoiler_protection(form.get("spoiler_protection"))
    if "content_region" in form:
        user["content_region"] = normalize_content_region(form.get("content_region"))
    if form.get("excluded_genres__present") == "1" or "excluded_genres" in form:
        user["excluded_genres"] = list(dict.fromkeys(value for value in form.getlist("excluded_genres") if value in ANILIST_GENRE_SET))
    if form.get("excluded_tags__present") == "1" or "excluded_tags" in form:
        user["excluded_tags"] = list(dict.fromkeys(value for value in form.getlist("excluded_tags") if value in ANILIST_TAG_SET))
    if form.get("excluded_keywords__present") == "1" or "excluded_keywords" in form:
        words = {}
        for value in form.get("excluded_keywords", "").split(","):
            word = value.strip()
            if 2 <= len(word) <= 40:
                words.setdefault(word.casefold(), word)
                if len(words) == 30:
                    break
        user["excluded_keywords"] = list(words.values())
    if "show_recap_tags" in form:
        user["show_recap_tags"] = form.get("show_recap_tags") == "true"
    if "skip_filler_episodes" in form:
        user["skip_filler_episodes"] = form.get("skip_filler_episodes") == "true"
    if "skip_mixed_episodes" in form:
        user["skip_mixed_episodes"] = form.get("skip_mixed_episodes") == "true"
    if "skip_recap_episodes" in form:
        user["skip_recap_episodes"] = form.get("skip_recap_episodes") == "true"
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
        prov = (form.get("meta_poster_provider") or "auto").strip().lower()
        user["meta_poster_provider"] = prov if prov in ("auto", "anilist", "kitsu", "mal", "tvdb") else "auto"
        # Saved from the form that offers "Same as Metadata provider", so a concrete pick is a real override.
        user["artwork_sources_independent"] = True

    if "meta_backdrop_provider" in form:
        from app.lib.meta_providers import normalize_backdrop_pref
        raw_backdrop = (form.get("meta_backdrop_provider") or "auto").strip().lower()
        user["meta_backdrop_provider"] = "auto" if raw_backdrop == "auto" else normalize_backdrop_pref(raw_backdrop)
        user["artwork_sources_independent"] = True

    if "meta_artwork_provider" in form:
        user["meta_artwork_provider"] = form.get("meta_artwork_provider", "anilist").lower()

    if "meta_airing_provider" in form:
        user["meta_airing_provider"] = form.get("meta_airing_provider", "anilist").lower()

    if "cast_source" in form:
        user["cast_source"] = normalize_cast_source(form.get("cast_source"))

    if "rec_item_slots" in form and not user.get("is_guest"):
        user["rec_item_slots"] = slot_count(form.get("rec_item_slots"))
    if "rec_theme_rows" in form and not user.get("is_guest"):
        user["rec_theme_rows"] = theme_count(form.get("rec_theme_rows"))

    if "enable_recommendations" in form:
        user["enable_recommendations"] = form.get("enable_recommendations") == "true"
    if "recommendations_filter_watched" in form:
        user["recommendations_filter_watched"] = form.get("recommendations_filter_watched") == "true"
    if "enable_ai_recommendations" in form:
        user["enable_ai_recommendations"] = form.get("enable_ai_recommendations") in ("true", "on", "1")
    if "enable_discovery_catalogs" in form:
        user["enable_discovery_catalogs"] = form.get("enable_discovery_catalogs") == "true"
    if "discover_source" in form:
        src = (form.get("discover_source") or "blend").strip().lower()
        user["discover_source"] = src if src in ("blend", "anilist", "mal") else "blend"

    if not user.get("is_guest") and ("custom_catalogs_json" in form or "mdblist_api_key" in form):
        from app.routes.catalog.custom import (
            validate_custom_catalog_changes,
            validate_custom_catalogs_list,
            validate_mdblist_key,
        )

        existing_entries = user.get("custom_catalogs") or []
        raw_custom = []
        validated_custom = existing_entries
        try:
            if "mdblist_api_key" in form:
                user["mdblist_api_key"] = validate_mdblist_key(form.get("mdblist_api_key", ""))
            if "custom_catalogs_json" in form:
                raw_custom = json.loads(form.get("custom_catalogs_json") or "[]")
                validated_custom = validate_custom_catalogs_list(raw_custom, existing_entries)
                user["custom_catalogs"] = validated_custom
            await validate_custom_catalog_changes(
                str(uid), existing_entries, validated_custom, previous_mdb_key, user.get("mdblist_api_key") or "",
                content_region=user.get("content_region"),
            )
        except (ValueError, TypeError) as exc:
            msg = str(exc) if isinstance(exc, ValueError) else "Invalid imported catalog data."
            if not has_request_context() or _wants_json():
                return {"status": "error", "message": msg}, 400
            await flash(msg, "danger")
            return redirect(url_for("ui.configure"))

        # Reconcile browser placeholders without rewriting any installed or built-in IDs.
        for raw_item, val_item in zip(raw_custom, validated_custom, strict=False):
            raw_id = str(raw_item.get("id") or "").strip()
            if raw_id.startswith("pending_"):
                temp_id_map[raw_id] = val_item["id"]

        if temp_id_map:
            rewritten = dict(form)
            if rewritten.get("sorted_catalogs"):
                parts = [temp_id_map.get(p.strip(), p.strip()) for p in rewritten["sorted_catalogs"].split(",") if p.strip()]
                rewritten["sorted_catalogs"] = ",".join(parts)
            for old_id, new_id in temp_id_map.items():
                if f"cat_{old_id}" in rewritten:
                    rewritten[f"cat_{new_id}"] = rewritten.pop(f"cat_{old_id}")
            if rewritten.get("catalog_configs"):
                try:
                    cfg_obj = json.loads(rewritten["catalog_configs"])
                    if isinstance(cfg_obj, dict):
                        for old_id, new_id in temp_id_map.items():
                            if old_id in cfg_obj:
                                cfg_obj[new_id] = cfg_obj.pop(old_id)
                        rewritten["catalog_configs"] = json.dumps(cfg_obj)
                except (ValueError, TypeError):
                    pass

            class _FormProxy:
                def __init__(self, orig, mapping):
                    self._orig = orig
                    self._mapping = mapping

                def get(self, key, default=None):
                    return self._mapping.get(key, default)

                def getlist(self, key):
                    return self._orig.getlist(key) if hasattr(self._orig, "getlist") else []

                def __contains__(self, key):
                    return key in self._mapping

                def keys(self):
                    return self._mapping.keys()

            form = _FormProxy(form, rewritten)
    if "enable_dubbed_catalogs" in form:
        user["enable_dubbed_catalogs"] = form.get("enable_dubbed_catalogs") == "true"
    if "dubbed_language" in form:
        from app.services.dub_service import normalize_dub_language

        user["dubbed_language"] = normalize_dub_language(form.get("dubbed_language"))

    if "poster_provider" in form:
        provider = form.get("poster_provider", "none").strip()
        keep = provider in ("none", "rpdb", "top_poster", "custom") or provider == loaded_user.get("poster_provider")
        user["poster_provider"] = provider if keep else "none"
    if "badge_style" in form:
        user["badge_style"] = form.get("badge_style", "modern").strip()
    if "custom_poster_pattern" in form:
        try:
            user["custom_poster_pattern"] = validate_art_pattern(
                "custom_poster_pattern", form.get("custom_poster_pattern", "")
            )
        except ValueError as exc:
            return await _art_validation_error(exc)
        # Older forms omitted the provider while the poster URL controlled it.
        if "poster_provider" not in form:
            if user["custom_poster_pattern"]:
                user["poster_provider"] = "custom"
            elif user.get("poster_provider") == "custom":
                user["poster_provider"] = "none"

    rpdb_task = None
    gemini_task = None
    top_poster_task = None
    fanart_task = None
    deepseek_task = None
    rpdb_key = user.get("rpdb_api_key", "")
    # Use the submitted values for the legacy default when the switch itself is absent.
    gemini_key = (form.get("gemini_api_key", user.get("gemini_api_key")) or "").strip()
    deepseek_key = (form.get("deepseek_api_key", user.get("deepseek_api_key")) or "").strip()
    fanart_key = user.get("fanart_personal_key", "")

    if "ai_provider" in form:
        ai_prov = (form.get("ai_provider") or "gemini").strip().lower()
        user["ai_provider"] = ai_prov if ai_prov in ("gemini", "deepseek") else "gemini"

    if "rpdb_api_key" in form:
        rpdb_key = form.get("rpdb_api_key", "").strip()
        if rpdb_key and not is_safe_poster_key(rpdb_key):
            return await _art_validation_error(ValueError("RPDB API key contains unsupported characters."))
        if rpdb_key != user.get("rpdb_api_key", ""):
            user["rpdb_key_valid"] = False
        user["rpdb_api_key"] = rpdb_key
        if rpdb_key:
            from app.services.poster import validate_rpdb_api_key

            rpdb_task = validate_rpdb_api_key(rpdb_key)
        else:
            user["rpdb_key_valid"] = False
            user["rpdb_key_last_checked"] = None

    if "top_poster_key" in form:
        top_key = form.get("top_poster_key", "").strip()
        if top_key and not is_safe_poster_key(top_key):
            return await _art_validation_error(ValueError("TOP Posters API key contains unsupported characters."))
        if top_key != user.get("top_poster_key", ""):
            user["top_key_valid"] = False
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
        if gemini_key != user.get("gemini_api_key", ""):
            user["gemini_key_valid"] = False
        user["gemini_api_key"] = gemini_key
        if gemini_key and ai_recs_active:
            gemini_task = check_gemini_api_key_valid(gemini_key)
        elif not gemini_key:
            user["gemini_key_valid"] = False

    if "deepseek_api_key" in form:
        if deepseek_key != user.get("deepseek_api_key", ""):
            user["deepseek_key_valid"] = False
        user["deepseek_api_key"] = deepseek_key
        if deepseek_key and ai_recs_active:
            from .validation import check_deepseek_api_key_valid

            deepseek_task = check_deepseek_api_key_valid(deepseek_key)
        elif not deepseek_key:
            user["deepseek_key_valid"] = False

    if "fanart_personal_key" in form:
        fanart_key = form.get("fanart_personal_key", "").strip()
        if fanart_key != user.get("fanart_personal_key", ""):
            user["fanart_key_valid"] = False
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

    if form.get("rec_excluded_movie_genres__present") == "1" or "rec_excluded_movie_genres" in form:
        user["rec_excluded_movie_genres"] = form.getlist("rec_excluded_movie_genres")
    if form.get("rec_excluded_series_genres__present") == "1" or "rec_excluded_series_genres" in form:
        user["rec_excluded_series_genres"] = form.getlist("rec_excluded_series_genres")

    migrated = False
    if not user.get("manifest_token") or user.get("allow_legacy_uid", True):
        user["manifest_token"] = user.get("manifest_token") or token_urlsafe(16)
        user["allow_legacy_uid"] = False
        migrated = True

    old_theme_count = theme_count(loaded_user.get("rec_theme_rows"))
    new_theme_count = theme_count(user.get("rec_theme_rows"))
    try:
        if new_theme_count == old_theme_count:
            user, status = _save_preferences(loaded_user, user, form, edit_kitsu, migrated)
        else:
            with account_lock(str(uid)):
                if new_theme_count > old_theme_count and users_collection.find_one({
                    **user_document_selector(loaded_user), **observed_user_fields(loaded_user, ("rec_theme_rows",)),
                }, {"_id": 1}):
                    # Recover an interrupted prune before an old ID becomes visible again.
                    prune_theme_map(str(uid), old_theme_count)
                user, status = _save_preferences(loaded_user, user, form, edit_kitsu, migrated)
                if status == 200 and new_theme_count < old_theme_count:
                    try:
                        prune_theme_map(str(uid), new_theme_count)
                    except PyMongoError as error:
                        # The saved count already hides these IDs. A later increase prunes them before enabling them.
                        logger.warning("Could not prune disabled theme rows: %s", type(error).__name__)
    except LinkConflict:
        status = 409
    except Exception as error:
        logger.warning("Could not write configure preferences: %s", type(error).__name__)
        status = 503
    if status != 200:
        return await _configure_save_error(status)

    if previous_mdb_key and previous_mdb_key != (user.get("mdblist_api_key") or ""):
        from app.routes.catalog.custom import evict_mdblist_key_cache

        evict_mdblist_key_cache(str(uid), previous_mdb_key)

    loaded_user.clear()
    loaded_user.update(user)

    if not user.get("is_guest") and old_catalogs != _manifest_signature(user):
        from app.services.stremio_catalog_push import request_push

        request_push(str(uid))
    if disable_tracking:
        try:
            await asyncio.to_thread(clear_user_events, str(uid), previous_consent)
        except Exception as error:
            logger.warning("Could not clear old playback events: %s", type(error).__name__)
    invalidate_user_watchlist_cache(uid)

    from config import Config
    token_or_uid = user.get("manifest_token") or uid
    manifest_url = build_manifest_url(user)
    manifest_magnet = f"stremio://{Config.REDIRECT_URL}/{token_or_uid}/manifest.json"

    # Save sends the whole form, so rebuild only when something recommendations depend on changed
    # (or they were just turned on, or a theme row was added), not on every Save.
    if user.get("enable_recommendations") and (
        not recs_were_on
        or new_theme_count > old_theme_count
        or recommendation_signature(user) != old_rec_signature
    ):
        from app.services.recommendations import trigger_recommendation_update_background

        trigger_recommendation_update_background(uid, force=True)

    deepseek_valid = user.get("deepseek_key_valid") if deepseek_task and user.get("deepseek_api_key") == deepseek_key else None
    fanart_valid = user.get("fanart_key_valid") if fanart_task and user.get("fanart_personal_key") == fanart_key else None
    rpdb_key = user.get("rpdb_api_key", "")
    gemini_key = user.get("gemini_api_key", "")
    deepseek_key = user.get("deepseek_api_key", "")
    fanart_key = user.get("fanart_personal_key", "")
    ai_recs_active = user.get("enable_ai_recommendations", bool(gemini_key or deepseek_key))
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

    success_msg = (
        "Your addon URL has changed for security. Click <strong class=\"text-white fw-bold\">Direct Install</strong> to re-add it in your app!"
        if migrated
        else "Preferences saved successfully!"
    )

    if validation_failed_msg:
        message = "Preferences saved, but: " + " & ".join(validation_failed_msg)
        status = "warning"
    else:
        message = success_msg
        status = "success"

    if _wants_json():
        return _configure_save_payload(
            user, uid, status, message, migrated, manifest_url, manifest_magnet,
            deepseek_valid=deepseek_valid, fanart_valid=fanart_valid, temp_id_map=temp_id_map,
        )
    if has_request_context():
        await flash(message, status)
    return None


def _wants_json() -> bool:
    return has_request_context() and (
        request.headers.get("Accept") == "application/json"
        or request.headers.get("X-Requested-With") == "XMLHttpRequest"
        or request.is_json
    )


async def _configure_save_error(status):
    messages = {
        401: "User not found. Please log in again.",
        409: "Settings changed elsewhere, reload and try again.",
        503: "Could not save preferences. Please try again.",
    }
    if not has_request_context():
        return {"status": "error", "message": messages[status]}, status
    if status == 401:
        session.pop("user", None)
    if _wants_json():
        return {"status": "error", "message": messages[status]}, status
    await flash(messages[status], "danger")
    return redirect(url_for("ui.index" if status == 401 else "ui.configure"))


def _configure_save_payload(
    user, uid, status, message, migrated, manifest_url, manifest_magnet, *, deepseek_valid, fanart_valid, temp_id_map
):
    return {
        "status": status,
        "message": message,
        "migrated": migrated,
        "manifest_token": user.get("manifest_token") or uid,
        "manifest_url": manifest_url,
        "manifest_magnet": manifest_magnet,
        "rpdb_valid": user.get("rpdb_key_valid", False),
        "top_valid": user.get("top_key_valid", False),
        "gemini_valid": user.get("gemini_key_valid", False),
        "deepseek_valid": deepseek_valid,
        "fanart_valid": fanart_valid,
        "custom_catalog_ids": temp_id_map,
        "mdblist_key_saved": bool(user.get("mdblist_api_key")),
    }

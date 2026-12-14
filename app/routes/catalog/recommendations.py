import random
from datetime import date

from quart import request

from app.routes.catalog.formatting import format_catalog_metas_async
from app.routes.catalog.sorting import (
    apply_catalog_dub_filter,
    apply_content_filters,
    get_catalog_sorting,
    is_catalog_shuffle_enabled,
    resolve_title_lang,
    sort_watchlist_items,
)
from app.routes.utils import respond_with
from app.services.recommendations import (
    get_cached_recommendations,
    get_popular_fallbacks,
    trigger_recommendation_update_background,
)
from app.services.recommendations.filters import matches_filters
from app.services.recommendations.pipeline.top_picks import diverse_top_picks, eligible_fallbacks
from app.services.recommendations.slots import (
    LEGACY_LIKED_ID,
    SLOT_IDS,
    normalize_slot_settings,
    read_or_assign_slots,
    slot_count,
    union_slot_items,
    visible_slot_ids,
)
from app.services.recommendations.themes import (
    LEGACY_THEME_ID,
    THEME_IDS,
    normalize_theme_settings,
    read_theme_map,
    theme_allowed,
    visible_theme_ids,
)


async def respond_private_recommendations(metas):
    response = await respond_with({"metas": metas})
    response.headers["Cache-Control"] = "private, no-store"
    return response


async def handle_recommendations_catalog(user, user_id, catalog_type, catalog_id, filters, extras=""):
    is_theme = catalog_id in (*THEME_IDS, LEGACY_THEME_ID)
    private = is_theme or catalog_id in (*SLOT_IDS, LEGACY_LIKED_ID)
    is_preview = bool(request.args.get("preview") or request.args.get("limit"))
    enabled = user.get("enable_recommendations", False) and not user.get("is_guest")

    pending = {}

    async def respond(metas):
        if private:
            return await respond_private_recommendations(metas)
        if pending:
            return await respond_with({"metas": metas}, max_age=300, stale_while_revalidate=600)
        if not metas:
            return await respond_with({"metas": []})
        return await respond_with({"metas": metas}, max_age=3600, stale_while_revalidate=7200)

    if not enabled and (private or not is_preview):
        return await respond([])
    if catalog_id in SLOT_IDS and catalog_id not in SLOT_IDS[:slot_count(user.get("rec_item_slots"))]:
        return await respond([])
    if catalog_id in THEME_IDS and catalog_id not in visible_theme_ids(user):
        return await respond([])

    cache = {} if is_theme else get_cached_recommendations(user_id) or {}
    alias_union = False
    if enabled:
        trigger_recommendation_update_background(user_id)

    if catalog_id == LEGACY_THEME_ID:
        user = normalize_theme_settings(user)
        active_themes = visible_theme_ids(user)
        if not active_themes:
            return await respond([])
        configs = dict(user.get("catalog_configs") or {})
        configs[LEGACY_THEME_ID] = configs.get(active_themes[0]) or {}
        user = {**user, "catalog_configs": configs}
        theme_map = read_theme_map(user_id)
        alias_union = True
        rows = []
        for theme in active_themes:
            row = theme_map.get(theme) or {}
            if not row or not theme_allowed(row, user):
                continue
            items = [item for item in row.get("items") or () if matches_filters(item, user, strict_metadata=True)]
            rows.append(await apply_catalog_dub_filter(items, user, theme))
        metas = union_slot_items(rows)
    elif catalog_id in THEME_IDS:
        user = normalize_theme_settings(user)
        row = read_theme_map(user_id).get(catalog_id) or {}
        if not row or not theme_allowed(row, user):
            return await respond([])
        metas = [item for item in row.get("items") or () if matches_filters(item, user, strict_metadata=True)]
    elif catalog_id in SLOT_IDS:
        row = (cache.get("slot_map") or {}).get(catalog_id) or {}
        if not row or (user.get("hide_nsfw", True) and row.get("is_adult")):
            return await respond([])
        user = normalize_slot_settings(user)
        metas = [item for item in row.get("items") or [] if matches_filters(item, user)]
    elif catalog_id == LEGACY_LIKED_ID:
        user = normalize_slot_settings(user)
        if first_slot := visible_slot_ids(user)[:1]:
            # The fixed-name row stands in for the slots, so it wears the first slot's row settings
            # (sorting, shuffle, artwork), as in the manifest.
            configs = dict(user.get("catalog_configs") or {})
            configs[LEGACY_LIKED_ID] = configs.get(first_slot[0]) or {}
            user = {**user, "catalog_configs": configs}
        # Apps that keep install-day row names never fetch the manifest again, so this row
        # does the daily slot rotation itself rather than waiting for a manifest build.
        # The map it returns is authoritative, even when empty (the last seed was dropped).
        if cache and user.get("uid"):
            slot_map = read_or_assign_slots(user)
        else:
            slot_map = cache.get("slot_map") or {}
        if cache.get("slots_ever_assigned") or slot_map:
            alias_union = True
            rows = []
            for slot in visible_slot_ids(user):
                row = slot_map.get(slot) or {}
                if user.get("hide_nsfw", True) and row.get("is_adult"):
                    continue
                items = [item for item in row.get("items") or [] if matches_filters(item, user)]
                rows.append(await apply_catalog_dub_filter(items, user, slot))
            metas = union_slot_items(rows)
        else:
            metas = cache.get("liked_items", [])
    elif catalog_id in {"anisync_rec", "anisync_loved"}:
        field, start = ("rec_items", 0) if catalog_id == "anisync_rec" else ("loved_items", 15)
        if field in cache:
            metas = [item for item in cache[field] if matches_filters(item, user)]
        elif is_preview and not enabled:
            metas = get_popular_fallbacks()[start:start + 15]
        elif user.get("recommendations_filter_watched", True):
            # Until the first snapshot, there is no watched history to filter against.
            metas = []
        else:
            fallback = eligible_fallbacks(get_popular_fallbacks(), user)
            metas = diverse_top_picks([], fallback, limit=15) if start == 0 else (fallback[start:] + fallback[:start])[:15]
    else:
        return await respond([])

    # Filter to only dubbed anime if user has enabled dubbed for this catalog
    count = len(metas)
    if not alias_union:
        metas = await apply_catalog_dub_filter(metas, user, catalog_id)
    dub_filtered = len(metas) != count
    metas = await apply_content_filters(metas, user, catalog_id, context="catalog", pending=pending)
    if enabled and catalog_id == "anisync_rec" and dub_filtered:
        metas = diverse_top_picks(metas, [])

    # Apply Custom Sorting for Recommendation Catalogs if enabled
    is_custom_sort, sort_by, sort_order = get_catalog_sorting(user, catalog_id, None, url_filters=filters)
    if is_custom_sort:
        metas = sort_watchlist_items(metas, sort_by, sort_order, tracker_type="stremio", title_lang=resolve_title_lang(user))

    # Shuffle if enabled (only when not custom sorted; deterministic daily seed for stable paging)
    if is_catalog_shuffle_enabled(user, catalog_id) and (not is_custom_sort or sort_by == "default"):
        metas = list(metas)
        seed_key = f"{user_id}_{catalog_id}_{date.today().isoformat()}"
        random.Random(seed_key).shuffle(metas)

    # Handle pagination skip
    try:
        offset = max(0, int(filters.get("skip", 0)))
    except (ValueError, TypeError):
        offset = 0
    try:
        limit_val = request.args.get("limit") or filters.get("limit")
        page_limit = max(1, min(100, int(limit_val))) if limit_val else 40
    except (ValueError, TypeError):
        page_limit = 40

    metas = metas[offset : offset + page_limit]
    formatted_metas = await format_catalog_metas_async(metas, user, catalog_type, catalog_id)
    return await respond(formatted_metas)

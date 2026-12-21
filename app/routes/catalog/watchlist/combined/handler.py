import asyncio

from quart import request

from app.lib.catalog_defaults import new_episode_badge_enabled
from app.lib.id_resolver import bulk_resolve_to_kitsu
from app.lib.log import get_logger
from app.routes.catalog.formatting import format_catalog_metas_async
from app.routes.catalog.sorting import apply_catalog_dub_filter, get_catalog_sorting, prefilter_dubbed_entries
from app.routes.utils import respond_with
from app.services.db.ids import get_authoritative_aliases_by_kitsu

from ..common import fetch_anilist_details_in_bulk, schedule_watchlist_kitsu_resolution
from ..kitsu import active_kitsu_link, kitsu_link_is_current
from .airing import filter_airing_candidates
from .fetcher import fetch_combined_kitsu_list, fetch_combined_tracker_lists
from .formatter import format_combined_page_metas
from .merger import merge_tracker_entries
from .sorter import sort_and_paginate_combined_items

logger = get_logger("catalog")
_KITSU_STATUSES = {
    "watching": "current",
    "plan_to_watch": "planned",
    "completed": "completed",
    "paused_on_hold": "on_hold",
    "dropped": "dropped",
}


async def handle_combined_catalog(user, user_id, catalog_type, catalog_id, filters, extras=""):
    """
    Main catalog handler for unified multi-tracker watchlists (comb_watching, comb_plan_to_watch, etc.).
    Aggregates and deduplicates items across MAL, AniList, and Simkl, applies sorting and filtering,
    and returns a paginated Stremio catalog response.
    """
    mal_enabled = user.get("mal_access_token") and user.get("mal_enabled", True) and not user.get("mal_token_expired")
    anilist_enabled = user.get("anilist_token") and user.get("anilist_enabled", True) and not user.get("anilist_token_expired")
    simkl_enabled = user.get("simkl_access_token") and user.get("simkl_enabled", True) and not user.get("simkl_token_expired")

    kitsu_link = active_kitsu_link(user) if user.get("enable_catalogs", True) else None
    if not any((mal_enabled, anilist_enabled, simkl_enabled, kitsu_link)):
        return await respond_with({"metas": []})

    comb_status = catalog_id.split("comb_")[1]

    # Map combined status to individual tracker statuses
    mal_status = None
    al_status = None
    simkl_status = None
    if comb_status == "watching":
        mal_status = "watching"
        al_status = "CURRENT"
        simkl_status = "watching"
    elif comb_status == "plan_to_watch":
        mal_status = "plan_to_watch"
        al_status = "PLANNING"
        simkl_status = "plantowatch"
    elif comb_status == "completed":
        mal_status = "completed"
        al_status = "COMPLETED"
        simkl_status = "completed"
    elif comb_status == "paused_on_hold":
        mal_status = "on_hold"
        al_status = "PAUSED"
        simkl_status = "hold"
    elif comb_status == "dropped":
        mal_status = "dropped"
        al_status = "DROPPED"
        simkl_status = "dropped"

    try:
        offset = max(0, int(filters.get("skip", 0)))
    except (ValueError, TypeError):
        offset = 0
    try:
        limit_val = request.args.get("limit") or filters.get("limit")
        page_limit = max(1, min(100, int(limit_val))) if limit_val else 40
    except (ValueError, TypeError):
        page_limit = 40

    metas = []
    kitsu_contributed = partial = False
    try:
        fetch_status: dict = {}
        tracker_lists, library = await asyncio.gather(
            fetch_combined_tracker_lists(
                user, user_id, mal_enabled, anilist_enabled, simkl_enabled, mal_status, al_status, simkl_status,
                fetch_status=fetch_status,
            ),
            fetch_combined_kitsu_list(user, kitsu_link, _KITSU_STATUSES.get(comb_status)),
        )
        drop_simkl_only = fetch_status.get("primary_ok", bool(mal_enabled or anilist_enabled))
        partial = not library.complete
        kitsu_status = _KITSU_STATUSES.get(comb_status)
        kitsu_entries = [
            item for item in library.entries if isinstance(item, dict) and item.get("status") in (None, kitsu_status)
        ]
        metas, kitsu_contributed = await _render_combined_list(
            user, user_id, catalog_type, catalog_id, comb_status, filters, offset, page_limit, tracker_lists, kitsu_entries,
            drop_simkl_only=drop_simkl_only,
        )
        if kitsu_contributed and kitsu_link and not kitsu_link_is_current(user_id, kitsu_link):
            # Rebuild from the other trackers if the Kitsu account changed while rendering.
            partial = True
            metas = []
            metas, kitsu_contributed = await _render_combined_list(
                user, user_id, catalog_type, catalog_id, comb_status, filters, offset, page_limit, tracker_lists, (),
                drop_simkl_only=drop_simkl_only,
            )
    except Exception:
        partial = partial or bool(kitsu_link)
        logger.exception("Combined watchlist catalog load failed for status %s", comb_status)

    if not metas and offset == 0 and simkl_enabled:
        from app.routes.install_access import simkl_paused_meta
        from app.services.db.tokens import simkl_pause_until

        pause_until = simkl_pause_until(str(user.get("uid") or user_id))
        if pause_until is not None:
            cat_cfg = (user.get("catalog_configs") or {}).get(catalog_id, {})
            cat_shapes = user.get("catalog_shapes") or {}
            is_landscape = (
                (isinstance(cat_cfg, dict) and cat_cfg.get("shape") == "landscape")
                or cat_shapes.get(catalog_id) == "landscape"
            )
            response = await respond_with({"metas": [simkl_paused_meta(pause_until, landscape=is_landscape)]})
            response.headers["Cache-Control"] = "no-store"
            return response

    if kitsu_contributed or partial:
        response = await respond_with({"metas": metas})
        response.headers["Cache-Control"] = "private, no-store" if kitsu_contributed else "no-store"
        return response
    return await respond_with({"metas": metas}, max_age=300, stale_while_revalidate=600)


async def _render_combined_list(
    user, user_id, catalog_type, catalog_id, comb_status, filters, offset, page_limit, tracker_lists, kitsu_entries,
    *, drop_simkl_only: bool = False,
):
    aliases = get_authoritative_aliases_by_kitsu({str(item.get("kitsu_id") or "") for item in kitsu_entries})
    combined_items = merge_tracker_entries(*tracker_lists, kitsu_entries, aliases)
    if comb_status == "watching" and drop_simkl_only:
        combined_items = [
            item for item in combined_items
            if not (
                item.get("simkl_item")
                and not item.get("mal_item")
                and not item.get("anilist_item")
                and not item.get("kitsu_item")
            )
        ]

    # Taken before the dub filter: the guard must also cover native Kitsu rows it removes.
    native_kitsu_ids = {item["kitsu_id"] for item in combined_items if item.get("kitsu_item")}

    def combined_dub_ref(item):
        ref = {"mal_id": item.get("mal_id"), "anilist_id": item.get("anilist_id"), "simkl_id": item.get("simkl_id")}
        for field, prefix in (("kitsu_id", "kitsu"), ("anilist_id", "anilist")):
            if str(item.get(field) or "").isdigit():
                ref["id"] = f"{prefix}:{item[field]}"
                break
        return ref

    combined_items, dub_prefiltered = await prefilter_dubbed_entries(
        combined_items, user, catalog_id, combined_dub_ref, blocked_kitsu_ids=native_kitsu_ids,
    )
    title_lang = user.get("title_language", "english")

    comb_map = {
        "watching": "watching",
        "plan_to_watch": "planning",
        "completed": "completed",
        "paused_on_hold": "on_hold",
        "dropped": "dropped",
    }
    category_key = comb_map.get(comb_status, "watching")

    custom_sort_enabled, sort_by, _ = get_catalog_sorting(
        user, catalog_id, category_key, url_filters=filters
    )

    bulk_details = {}
    enable_new_ep_badge = new_episode_badge_enabled(user)
    sort_by_new_ep = user.get("sort_by_new_episodes", False)
    needs_bulk = ((enable_new_ep_badge or sort_by_new_ep) and comb_status in ["watching", "plan_to_watch"]) or (
        custom_sort_enabled and sort_by in ["airing_date", "score"] and comb_status in ["watching", "plan_to_watch"]
    )
    if needs_bulk:
        airing_mal_ids, airing_al_ids = filter_airing_candidates(combined_items)
        if airing_mal_ids or airing_al_ids:
            bulk_details = await fetch_anilist_details_in_bulk(
                airing_mal_ids, anilist_ids=airing_al_ids, namespaced=bool(native_kitsu_ids)
            )

    paged_items = sort_and_paginate_combined_items(
        combined_items,
        user,
        catalog_id,
        comb_status,
        filters,
        bulk_details=bulk_details,
        offset=offset,
        page_limit=page_limit,
    )

    # Resolve Kitsu IDs in bulk
    mal_ids = [str(x["mal_id"]) for x in paged_items if x["mal_id"]]
    anilist_ids = [str(x["anilist_id"]) for x in paged_items if x["anilist_id"]]
    simkl_ids = [str(x["simkl_id"]) for x in paged_items if x["simkl_id"]]
    kitsu_mappings = await bulk_resolve_to_kitsu(
        mal_ids=mal_ids, anilist_ids=anilist_ids, simkl_ids=simkl_ids, skip_external=True
    )

    if native_kitsu_ids:
        # A guessed or conflicting display alias must never duplicate a native Kitsu card.
        kitsu_mappings = {key: value for key, value in kitsu_mappings.items() if value not in native_kitsu_ids}

    # Collect unmapped items for background resolution (up to 10)
    unmapped_combined = []
    for x in paged_items:
        m_id = str(x["mal_id"]) if x.get("mal_id") else None
        a_id = str(x["anilist_id"]) if x.get("anilist_id") else None
        s_id = str(x["simkl_id"]) if x.get("simkl_id") else None
        has_kitsu = (
            x.get("kitsu_id")
            or (m_id and kitsu_mappings.get(f"mal:{m_id}"))
            or (a_id and kitsu_mappings.get(f"anilist:{a_id}"))
            or (s_id and kitsu_mappings.get(f"simkl:{s_id}"))
        )
        if not has_kitsu:
            if a_id:
                unmapped_combined.append(("anilist", a_id, m_id))
            elif m_id:
                unmapped_combined.append(("mal", m_id, None))
    schedule_watchlist_kitsu_resolution(unmapped_combined)

    # If title language is not romaji, resolve missing titles for Simkl-exclusive items on the current page
    if title_lang != "romaji":
        missing_simkl_al_ids = []
        missing_simkl_mal_ids = []
        for p_item in paged_items:
            if p_item.get("simkl_item") and not p_item.get("anilist_item") and not p_item.get("mal_item"):
                s_obj = p_item["simkl_item"].get("show") or p_item["simkl_item"].get("anime") or p_item["simkl_item"]
                if title_lang == "english" and s_obj.get("en_title"):
                    continue
                s_al_id = p_item.get("anilist_id")
                s_mal_id = p_item.get("mal_id")
                if s_al_id and s_al_id not in bulk_details:
                    missing_simkl_al_ids.append(s_al_id)
                elif s_mal_id and s_mal_id not in bulk_details:
                    missing_simkl_mal_ids.append(s_mal_id)
        if missing_simkl_al_ids or missing_simkl_mal_ids:
            page_titles_bulk = await fetch_anilist_details_in_bulk(
                missing_simkl_mal_ids, anilist_ids=missing_simkl_al_ids
            )
            bulk_details.update(page_titles_bulk)

    metas = format_combined_page_metas(
        paged_items,
        user,
        user_id,
        comb_status,
        bulk_details,
        kitsu_mappings,
    )

    if not dub_prefiltered:
        metas = await apply_catalog_dub_filter(metas, user, catalog_id)
    return await format_catalog_metas_async(metas, user, catalog_type, catalog_id), bool(native_kitsu_ids)

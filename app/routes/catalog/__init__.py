from quart import Blueprint

from app.lib.log import get_logger
from app.routes.catalog.discovery import (
    DISCOVERY_CAT_IDS,
    discovery_catalogs_loop,
    handle_discovery_catalog,
    trigger_discovery_catalogs_prefetch,
    update_discovery_catalogs_cache,
)
from app.routes.catalog.formatting import (
    _parse_stremio_filters,
    background_fetch_and_cache_filler,
    currently_fetching_pages,
    currently_fetching_pairs,
    format_catalog_metas,
    format_catalog_metas_async,
    get_anilist_title,
    get_jikan_semaphore,
    get_kitsu_title,
    get_mal_title,
    get_simkl_display_title,
    is_nsfw_meta,
    parse_iso_timestamp,
)
from app.routes.catalog.recommendations import handle_recommendations_catalog, respond_private_recommendations
from app.routes.catalog.search import handle_search_catalog
from app.routes.catalog.sorting import (
    apply_catalog_dub_filter,
    apply_content_filters,
    extract_item_metadata_fields,
    get_catalog_sorting,
    is_catalog_dubbed_enabled,
    is_catalog_shuffle_enabled,
    resolve_title_lang,
    sort_watchlist_items,
)
from app.routes.catalog.watchlist import (
    fetch_anilist_details_in_bulk,
    get_cached_anilist_user_anime_list,
    get_cached_mal_user_anime_list,
    get_cached_simkl_user_anime_list,
    handle_anilist_catalog,
    handle_combined_catalog,
    handle_mal_catalog,
    handle_simkl_catalog,
)
from app.routes.install_access import DOMAIN_NOTICE_ID, NOTICE_CATALOG, domain_notice_due, notice_metas, resolve_install
from app.routes.utils import is_valid_user_id, rate_limit, respond_with

# CRITICAL: Expose get_user and store_user for mock patches in tests (e.g. test_dubbed_catalogs)
from app.services.db import get_user, store_user
from app.services.recommendations.slots import REC_ROUTE_IDS
from app.services.recommendations.themes import LEGACY_THEME_ID, THEME_IDS

logger = get_logger("catalog")


catalog_bp = Blueprint("catalog", __name__)


async def _empty_catalog(catalog_id: str):
    if catalog_id in (*THEME_IDS, LEGACY_THEME_ID):
        return await respond_private_recommendations([])
    return await respond_with({"metas": []})


@catalog_bp.route("/catalog/<string:catalog_type>/<string:catalog_id>.json")
@catalog_bp.route("/catalog/<string:catalog_type>/<string:catalog_id>/<path:extras>.json")
@rate_limit(limit=120, period_seconds=60)
async def handle_root_catalog(catalog_type: str, catalog_id: str, extras: str = ""):
    return await _empty_catalog(catalog_id)


@catalog_bp.route("/<user_id>/catalog/<string:catalog_type>/<string:catalog_id>.json")
@catalog_bp.route("/<user_id>/catalog/<string:catalog_type>/<string:catalog_id>/<path:extras>.json")
@rate_limit(limit=120, period_seconds=60)
async def handle_catalog(user_id: str, catalog_type: str, catalog_id: str, extras: str = ""):
    if not is_valid_user_id(user_id):
        return await _empty_catalog(catalog_id)

    if catalog_id == "anime_tracker_search":
        catalog_id = "anisync_search"

    # We handle 'anime', 'series', and 'movie' catalog types, plus custom tracker types
    allowed_types = [
        "anime",
        "series",
        "movie",
        "Watching",
        "Plan to Watch",
        "Completed",
        "On Hold",
        "Dropped",
        "Planning",
        "Paused",
        "Repeating",
    ]
    if catalog_type not in allowed_types:
        return await _empty_catalog(catalog_id)

    access = resolve_install(user_id)
    if not access:
        logger.warning("Catalog request: Unknown user")
        return await _empty_catalog(catalog_id)
    if access.has_notice and catalog_id == NOTICE_CATALOG["id"] and catalog_type == NOTICE_CATALOG["type"]:
        skip = _parse_stremio_filters(extras).get("skip")
        metas = [] if skip not in (None, "", 0, "0") else notice_metas(access)
        response = await respond_with({"metas": metas})
        response.headers["Cache-Control"] = "no-store"
        return response
    if access.notice_only:
        return await _with_notices(await _empty_catalog(catalog_id), access, catalog_id, extras)
    if access.has_notice:
        return await _with_notices(
            await _user_catalog(access, user_id, catalog_type, catalog_id, extras), access, catalog_id, extras,
        )
    return await _user_catalog(access, user_id, catalog_type, catalog_id, extras)


_NOTICE_ROWS: dict[str, tuple[float, dict[str, bool]]] = {}
NOTICE_ROW_COUNT = 1
# Rows that 1.5.3 offered. Old installs keep their install-day catalog list, so a row added in
# 2.0 (favourites, new sources, recommendation slots) never loads there and can't carry the notice.
V153_CATALOG_IDS = frozenset({
    "mal_watching", "mal_plan_to_watch", "mal_completed", "mal_on_hold", "mal_dropped",
    "anilist_watching", "anilist_planning", "anilist_completed", "anilist_paused", "anilist_dropped",
    "anilist_repeating",
    "simkl_watching", "simkl_plantowatch", "simkl_completed", "simkl_hold", "simkl_dropped",
    "comb_watching", "comb_plan_to_watch", "comb_completed", "comb_paused_on_hold", "comb_dropped",
    "anisync_rec", "anisync_loved", "anisync_liked",
    "anisync_spotlight", "anisync_schedule", "anisync_seasonal", "anisync_trending",
    "anisync_top_airing", "anisync_highest_rated", "anisync_most_popular",
})


def _notice_rows(user: dict) -> dict[str, bool]:
    """The user's top row that an old install also has (catalog id -> landscape?).

    Most people never reorder after installing, so this is almost always the top row in the
    app too. Only rows that 1.5.3 offered count. Cached briefly: a Home screen loads every
    row at once.
    """
    import time

    from app.routes.manifest.catalogs import SHOW_PAGE_CATALOG_IDS, filter_user_catalogs

    uid = str(user.get("uid") or "")
    now = time.monotonic()
    cached = _NOTICE_ROWS.get(uid)
    if cached and now - cached[0] < 60:
        return cached[1]
    rows = {}
    for catalog in filter_user_catalogs(user):
        if catalog.get("id") in ("anisync_search", *SHOW_PAGE_CATALOG_IDS):
            continue
        if catalog.get("id") not in V153_CATALOG_IDS:
            continue
        if any(extra.get("isRequired") for extra in catalog.get("extra") or [] if isinstance(extra, dict)):
            continue
        rows.setdefault(catalog["id"], catalog.get("posterShape") == "landscape")
        if len(rows) >= NOTICE_ROW_COUNT:
            break
    if len(_NOTICE_ROWS) > 5000:
        _NOTICE_ROWS.clear()
    _NOTICE_ROWS[uid] = (now, rows)
    return rows


async def _with_notices(response, access, catalog_id: str, extras: str):
    """Put the notice poster first in the first page of the user's top row.

    Stremio keeps the catalog list from install day, so an old install never sees a new notice
    row. Its existing rows still load from here, so the notice goes in front of them. A cut-off
    install has nothing else to show, so every row gets it.
    """
    if _parse_stremio_filters(extras).get("skip") not in (None, "", 0, "0"):
        return response
    if access.notice_only:
        landscape = False
    else:
        try:
            rows = _notice_rows(access.user)
        except Exception as error:
            logger.warning("Could not pick notice rows: %s", type(error).__name__)
            return response
        if catalog_id not in rows:
            return response
        landscape = rows[catalog_id]
    try:
        body = await response.get_json()
    except Exception:
        return response
    if not isinstance(body, dict) or not isinstance(body.get("metas"), list):
        return response
    notices = notice_metas(access, landscape=landscape)
    if access.old_domain and not access.notice_only:
        try:
            due = domain_notice_due(str(access.user.get("uid") or ""))
        except Exception as error:
            logger.warning("Could not check domain notice views: %s", type(error).__name__)
            due = True
        if not due:
            notices = [meta for meta in notices if meta.get("id") != DOMAIN_NOTICE_ID]
    if not notices:
        return response
    shown = {meta.get("id") for meta in notices}
    body["metas"] = [*notices, *(meta for meta in body["metas"] if meta.get("id") not in shown)]
    updated = await respond_with(body)
    updated.status_code = response.status_code
    # Gone as soon as the user reinstalls, so the app must not keep this page.
    updated.headers["Cache-Control"] = "no-store"
    return updated


async def _user_catalog(access, user_id: str, catalog_type: str, catalog_id: str, extras: str):
    user = access.user
    canonical_uid = user.get("uid") or user_id

    from app.services.db import is_anilist_in_cooldown
    if is_anilist_in_cooldown(user):
        user["anilist_enabled"] = False

    filters = _parse_stremio_filters(extras)

    # Support live preview overrides (audio & dub_language) without mutating DB
    from quart import request
    audio_param = request.args.get("audio") or filters.get("audio")
    dubbed_param = request.args.get("dubbed") or filters.get("dubbed")
    dub_lang_param = (
        request.args.get("dub_language")
        or request.args.get("dub_lang")
        or filters.get("dub_language")
        or filters.get("dub_lang")
    )
    if audio_param is not None or dubbed_param is not None or dub_lang_param is not None:
        user = dict(user)
        cat_configs = dict(user.get("catalog_configs", {}) or {})
        cat_cfg = dict(cat_configs.get(catalog_id, {}) or {})
        if audio_param is not None:
            cat_cfg["audio"] = audio_param
            cat_cfg["dubbed"] = (audio_param == "dubbed")
        elif dubbed_param is not None:
            is_dub = str(dubbed_param).lower() in ("true", "1", "yes")
            cat_cfg["dubbed"] = is_dub
            cat_cfg["audio"] = "dubbed" if is_dub else "all"
        if dub_lang_param is not None:
            cat_cfg["dub_language"] = str(dub_lang_param).lower()
        cat_configs[catalog_id] = cat_cfg
        user["catalog_configs"] = cat_configs

    # 1. Discovery Catalogs
    if catalog_id in DISCOVERY_CAT_IDS:
        return await handle_discovery_catalog(user, user_id, catalog_type, catalog_id, filters, extras)

    # 2. Search Catalog
    if catalog_id == "anisync_search":
        return await handle_search_catalog(user, user_id, catalog_type, catalog_id, filters, extras)

    # 3. Recommendations Catalogs
    if catalog_id in REC_ROUTE_IDS:
        return await handle_recommendations_catalog(user, canonical_uid, catalog_type, catalog_id, filters, extras)

    # 4. Combined Watchlists
    if catalog_id.startswith("comb_"):
        return await handle_combined_catalog(user, canonical_uid, catalog_type, catalog_id, filters, extras)

    # 5. Simkl Watchlists
    if catalog_id.startswith("simkl_"):
        return await handle_simkl_catalog(user, canonical_uid, catalog_type, catalog_id, filters, extras)

    # 6. MAL Watchlists
    if catalog_id.startswith("mal_"):
        return await handle_mal_catalog(user, canonical_uid, catalog_type, catalog_id, filters, extras)

    if catalog_id.startswith("kitsu_"):
        from app.routes.catalog.watchlist.kitsu import handle_kitsu_catalog

        return await handle_kitsu_catalog(user, canonical_uid, catalog_type, catalog_id, filters, extras)

    # 7. AniList Watchlists
    if catalog_id.startswith("anilist_"):
        return await handle_anilist_catalog(user, canonical_uid, catalog_type, catalog_id, filters, extras)

    # 8. Imported Custom Catalogs
    if catalog_id.startswith("anisync_custom_"):
        from app.routes.catalog.custom import handle_custom_catalog

        return await handle_custom_catalog(user, canonical_uid, catalog_type, catalog_id, filters, extras)

    # 9. Hidden Show-Page Catalogs
    from app.routes.manifest.catalogs import SHOW_PAGE_CATALOG_IDS

    if catalog_id in SHOW_PAGE_CATALOG_IDS:
        from app.services.show_page_catalogs import handle_show_page_catalog

        return await handle_show_page_catalog(user, canonical_uid, catalog_type, catalog_id, filters, extras)

    return await respond_with({"metas": []})


@catalog_bp.route("/custom-catalog/preview", methods=["POST"])
@rate_limit(limit=20, period_seconds=60)
async def handle_custom_catalog_preview():
    from quart import request, session

    from app.routes.auth.access import owning_user
    from app.routes.catalog.custom import preview_custom_catalog

    user = owning_user(session)
    if not user:
        return {"ok": False, "error": "Sign in to preview imported catalogs."}, 401, {"Cache-Control": "no-store"}
    payload = await request.get_json(silent=True)
    body, status_code = await preview_custom_catalog(user, payload)
    return body, status_code, {"Cache-Control": "no-store"}


@catalog_bp.route("/custom-catalog/tmdb-providers", methods=["GET"])
@rate_limit(limit=60, period_seconds=60)
async def handle_custom_catalog_tmdb_providers():
    from quart import request, session

    from app.routes.auth.access import owning_user
    from app.services.tmdb import normalize_content_region
    from app.services.tmdb_streaming import get_nonempty_tmdb_watch_providers

    user = owning_user(session)
    if not user:
        return {"ok": False, "error": "Sign in to load streaming providers."}, 401, {"Cache-Control": "no-store"}

    media = (request.args.get("media") or "series").strip().lower()
    if media not in ("series", "movie", "both"):
        return {"ok": False, "error": "Media type must be series, movie, or both."}, 400, {"Cache-Control": "no-store"}

    region = normalize_content_region(request.args.get("region") or user.get("content_region"))
    try:
        providers = await get_nonempty_tmdb_watch_providers(media, region)
    except Exception:
        return {"ok": False, "error": "Could not load streaming providers right now."}, 502, {"Cache-Control": "no-store"}
    return {"ok": True, "region": region, "media": media, "providers": providers}, 200, {"Cache-Control": "no-store"}


__all__ = [
    "catalog_bp",
    "handle_root_catalog",
    "handle_catalog",
    "get_user",
    "store_user",
    "_parse_stremio_filters",
    "parse_iso_timestamp",
    "get_anilist_title",
    "get_kitsu_title",
    "get_mal_title",
    "get_simkl_display_title",
    "currently_fetching_pairs",
    "currently_fetching_pages",
    "get_jikan_semaphore",
    "background_fetch_and_cache_filler",
    "is_nsfw_meta",
    "format_catalog_metas",
    "format_catalog_metas_async",
    "extract_item_metadata_fields",
    "resolve_title_lang",
    "sort_watchlist_items",
    "get_catalog_sorting",
    "is_catalog_shuffle_enabled",
    "is_catalog_dubbed_enabled",
    "apply_catalog_dub_filter",
    "apply_content_filters",
    "DISCOVERY_CAT_IDS",
    "update_discovery_catalogs_cache",
    "discovery_catalogs_loop",
    "trigger_discovery_catalogs_prefetch",
    "handle_discovery_catalog",
    "handle_search_catalog",
    "handle_recommendations_catalog",
    "get_cached_mal_user_anime_list",
    "get_cached_anilist_user_anime_list",
    "get_cached_simkl_user_anime_list",
    "fetch_anilist_details_in_bulk",
    "handle_combined_catalog",
    "handle_simkl_catalog",
    "handle_mal_catalog",
    "handle_anilist_catalog",
]

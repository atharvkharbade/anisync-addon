import asyncio
import datetime
import random
from time import monotonic as _monotonic

from quart import request

from app.lib.log import get_logger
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
from app.services.db import db

from .builder import SOURCE_SWITCHABLE_DISCOVERY_IDS, update_discovery_catalogs_cache
from .constants import STALE_SUBGENRE_AFTER

logger = get_logger("catalog")


async def discovery_catalogs_loop():
    """Background loop to periodically pre-fetch and update discovery catalogs cache."""
    global _discovery_refresh_in_flight, _discovery_last_finished_at
    wake = _get_discovery_wake_event()
    # Wait a short bit after startup to avoid overloading AniList API during other startup tasks
    await asyncio.sleep(5)
    while True:
        _discovery_refresh_in_flight = True
        try:
            logger.info("Pre-fetching discovery catalogs cache...")
            await update_discovery_catalogs_cache()
            logger.info("Discovery catalogs cache successfully updated.")
        except Exception as e:
            logger.error("Error in discovery catalogs pre-fetch loop: %s", type(e).__name__)
        finally:
            _discovery_last_finished_at = _monotonic()
            _discovery_refresh_in_flight = False
            wake.clear()
        # Sleep for 12 hours (matching 12h cache TTL) minus a 5-minute buffer, or until woken.
        try:
            await asyncio.wait_for(wake.wait(), timeout=12 * 3600 - 300)
        except TimeoutError:
            pass


async def fribb_mappings_loop():
    """Background loop to periodically verify and refresh Fribb ID mappings daily."""
    await asyncio.sleep(10)
    while True:
        try:
            from app.lib.id_resolver.fribb import ensure_fribb_mappings
            from app.services.http import get_client

            await ensure_fribb_mappings(get_client())
        except Exception as e:
            logger.error("Error in fribb mappings refresh loop: %s", type(e).__name__)
        # Check every 6 h: ensure_fribb_mappings only downloads once the data is over 24 h old.
        # Sleeping exactly 24 h would land just inside that window and stretch refreshes to ~48 h.
        await asyncio.sleep(6 * 3600)


_DISCOVERY_WAKE_COOLDOWN_SECONDS = 600.0
_discovery_prefetch_task = None
_fribb_refresh_task = None
_discovery_wake_event: asyncio.Event | None = None
_discovery_wake_loop: asyncio.AbstractEventLoop | None = None
_discovery_refresh_in_flight = False
_discovery_last_finished_at: float | None = None


def _get_discovery_wake_event() -> asyncio.Event:
    global _discovery_wake_event, _discovery_wake_loop
    loop = asyncio.get_running_loop()
    if _discovery_wake_event is None or _discovery_wake_loop is not loop:
        _discovery_wake_event = asyncio.Event()
        _discovery_wake_loop = loop
    return _discovery_wake_event


def trigger_discovery_catalogs_prefetch(*, wake: bool = False):
    """Start background discovery catalogs prefetch and daily Fribb mappings loops if not already running."""
    global _discovery_prefetch_task, _fribb_refresh_task
    loop = asyncio.get_running_loop()
    running = (
        _discovery_prefetch_task is not None
        and not _discovery_prefetch_task.done()
        and _discovery_prefetch_task.get_loop() is loop
    )
    if not running:
        _discovery_prefetch_task = asyncio.create_task(discovery_catalogs_loop())
    elif wake and not _discovery_refresh_in_flight:
        if (
            _discovery_last_finished_at is None
            or (_monotonic() - _discovery_last_finished_at) >= _DISCOVERY_WAKE_COOLDOWN_SECONDS
        ):
            _get_discovery_wake_event().set()
    if (
        _fribb_refresh_task is None
        or _fribb_refresh_task.done()
        or _fribb_refresh_task.get_loop() is not loop
    ):
        _fribb_refresh_task = asyncio.create_task(fribb_mappings_loop())


async def handle_discovery_catalog(user, user_id, catalog_type, catalog_id, filters, extras=""):
    is_preview = bool(request.args.get("preview") or request.args.get("limit"))
    if not is_preview and not user.get("enable_discovery_catalogs", True if user.get("is_guest") else False):
        return await respond_with({"metas": []})

    discovery_col = db.get_collection("discovery_catalogs_cache")
    now = datetime.datetime.now(datetime.UTC).replace(tzinfo=None)

    genre = filters.get("genre")
    if genre in ("None", "All", ""):
        genre = None
    cache_key = f"{catalog_id}:{genre}" if genre else catalog_id
    discover_source = (user.get("discover_source") or "blend").strip().lower()
    use_source = (
        discover_source
        if catalog_id in SOURCE_SWITCHABLE_DISCOVERY_IDS and discover_source in ("anilist", "mal")
        else None
    )

    def _is_long_expired(doc: dict | None) -> bool:
        exp = doc.get("expires_at") if doc else None
        if exp is None:
            return False
        if getattr(exp, "tzinfo", None) is not None:
            exp = exp.replace(tzinfo=None)
        return exp < now - STALE_SUBGENRE_AFTER

    def _find_blend(key: str):
        return discovery_col.find_one({"catalog_id": key, "source": {"$exists": False}})

    def read_catalog():
        source_base = discovery_col.find_one({"catalog_id": catalog_id, "source": use_source}) if use_source else None
        base = source_base if source_base and source_base.get("metas") else _find_blend(catalog_id)
        selected = base
        if genre:
            selected = discovery_col.find_one({"catalog_id": cache_key, "source": use_source}) if use_source else None
            if _is_long_expired(selected):
                selected = None
            if (not selected or not selected.get("metas")) and source_base and catalog_id == "anisync_seasonal":
                matching = [m for m in source_base.get("metas", []) if m.get("season") == genre.upper()]
                if matching:
                    selected = {**source_base, "metas": matching}
            if not selected or not selected.get("metas"):
                selected = _find_blend(cache_key)
                if _is_long_expired(selected):
                    selected = None
            if (not selected or not selected.get("metas")) and base:
                base_metas = base.get("metas", [])
                if catalog_id == "anisync_schedule":
                    if genre == "Airing Today":
                        sub_metas = [m for m in base_metas if m.get("is_today")]
                    else:
                        sub_metas = [m for m in base_metas if m.get("airing_day") == genre]
                    # A day with no shows is a real (empty) answer, not a cache miss.
                    selected = {"metas": sub_metas, "expires_at": base.get("expires_at", now), "computed": True}
                elif catalog_id == "anisync_seasonal":
                    if genre in ["Winter", "Spring", "Summer", "Fall"]:
                        sub_metas = [m for m in base_metas if m.get("season") == genre.upper()]
                        selected = {"metas": sub_metas or base_metas, "expires_at": base.get("expires_at", now)}
                    else:
                        selected = base
                else:
                    selected = base
        return selected, base

    cached = None
    base_cached = None
    try:
        cached, base_cached = read_catalog()
    except Exception as e:
        logger.error("Failed to query discovery_catalogs_cache: %s", type(e).__name__)

    metas = []
    expired_computed = False
    cached_exp = cached.get("expires_at") if cached else None
    base_exp = base_cached.get("expires_at") if base_cached else None

    if cached and (cached.get("metas") or cached.get("computed")) and (cached_exp is None or cached_exp > now):
        metas = cached["metas"]
    elif cached and cached.get("computed"):
        metas = cached.get("metas", [])
        expired_computed = True
        if (cached_exp is not None and cached_exp <= now) or (base_exp is not None and base_exp <= now):
            trigger_discovery_catalogs_prefetch(wake=True)
    elif base_cached and base_cached.get("metas"):
        # Serve parent base catalog immediately — zero latency stall for invalid/missing genres!
        metas = (cached or {}).get("metas") or base_cached["metas"]
        if (cached_exp is not None and cached_exp <= now) or (base_exp is not None and base_exp <= now):
            trigger_discovery_catalogs_prefetch(wake=True)
    else:
        trigger_discovery_catalogs_prefetch(wake=True)
        return await respond_with({"metas": []}, max_age=30)

    # Filter to only dubbed anime if user has enabled dubbed for this catalog or globally
    metas = await apply_catalog_dub_filter(metas, user, catalog_id)
    pending = {}
    metas = await apply_content_filters(metas, user, catalog_id, context="catalog", genre=genre, pending=pending)

    # Apply Custom Sorting for Discovery Catalogs if enabled
    is_custom_sort, sort_by, sort_order = get_catalog_sorting(user, catalog_id, "watching", url_filters=filters)
    if is_custom_sort:
        metas = sort_watchlist_items(metas, sort_by, sort_order, tracker_type="stremio", title_lang=resolve_title_lang(user))

    # Shuffle if enabled and not explicitly custom sorted (deterministic daily seed per user/catalog for stable pagination)
    if is_catalog_shuffle_enabled(user, catalog_id) and (not is_custom_sort or sort_by == "default"):
        metas = list(metas)
        today_str = datetime.date.today().isoformat()
        seed_key = f"{user_id}_{catalog_id}_{today_str}"
        random.Random(seed_key).shuffle(metas)

    # Filter NSFW before slicing so the returned page length equals page_limit, preventing premature end-of-catalog
    hide_nsfw = user.get("hide_nsfw", True) if user else True
    if hide_nsfw:
        from app.routes.catalog.formatting import get_known_nsfw_kitsu_ids, is_nsfw_meta

        nsfw_kitsu_ids = get_known_nsfw_kitsu_ids(metas)

        def _is_discovery_item_nsfw(m: dict) -> bool:
            if is_nsfw_meta(m):
                return True
            raw_id = str(m.get("id") or "")
            kid = str(m.get("kitsu_id") or "")
            if not kid:
                if raw_id.startswith("kitsu:"):
                    parts = raw_id.split(":")
                    kid = parts[1] if len(parts) > 1 else ""
                elif raw_id.isdigit():
                    kid = raw_id
            return bool(kid and kid in nsfw_kitsu_ids)

        metas = [m for m in metas if not _is_discovery_item_nsfw(m)]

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
    if expired_computed:
        return await respond_with({"metas": formatted_metas}, max_age=30)
    return await respond_with(
        {"metas": formatted_metas},
        max_age=300 if pending else 3600,
        stale_while_revalidate=600 if pending else 7200,
    )

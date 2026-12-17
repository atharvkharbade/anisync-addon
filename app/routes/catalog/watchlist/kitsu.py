from datetime import UTC, datetime, timedelta

from quart import request

from app.lib.anilist_covers import stable_image
from app.api import kitsu as api
from app.lib.log import get_logger
from app.routes.catalog.formatting import filter_adult_catalog_metas, format_catalog_metas_async, get_kitsu_title
from app.routes.catalog.sorting import (
    apply_catalog_dub_filter,
    extract_item_metadata_fields,
    get_catalog_sorting,
    is_catalog_dubbed_enabled,
    is_catalog_shuffle_enabled,
    resolve_title_lang,
    shuffle_catalog_items,
    sort_watchlist_items,
)
from app.routes.utils import respond_with
from app.services.db import db, get_user
from app.services.db.kitsu_grants import KITSU_CATALOGS, get_kitsu_grant
from app.services.kitsu_user_auth import call_with_kitsu_token

logger = get_logger("catalog")
_SORT_CATEGORY = {"current": "watching", "planned": "planning"}


def active_kitsu_link(user: dict) -> str | None:
    if not user.get("kitsu_enabled", True):
        return None
    grant = get_kitsu_grant(user, {"link_id": 1, "token_expired": 1})
    return grant["link_id"] if grant and not grant.get("token_expired") else None


def kitsu_link_is_current(uid: str, link_id: str) -> bool:
    try:
        user = get_user(uid, provision_guest=False)
        return bool(user and str(user["uid"]) == uid and user.get("enable_catalogs", True)
                    and active_kitsu_link(user) == link_id)
    except Exception as error:
        logger.warning("Could not verify the Kitsu watchlist link: %s", type(error).__name__)
        return False


async def get_cached_kitsu_library(user: dict, link_id: str, status: str) -> api.LibraryResult:
    uid = str(user["uid"])
    cache = db.get_collection("user_watchlist_cache")
    key = {"uid": uid, "tracker": "kitsu", "status": status, "kitsu_link_id": link_id}
    cache_id = f"kitsu:{uid}:{link_id}:{status}"
    now = datetime.now(UTC).replace(tzinfo=None)
    try:
        cached = cache.find_one({"_id": cache_id, **key, "expires_at": {"$gt": now}})
        if cached:
            return api.LibraryResult(cached["data"], complete=True)
    except Exception as error:
        logger.warning("Could not read Kitsu watchlist cache: %s", type(error).__name__)

    library = await call_with_kitsu_token(
        uid,
        lambda token: api.get_library(token, str(user["kitsu_user_id"]), status),
        link_id=link_id,
    )
    if not kitsu_link_is_current(uid, link_id):
        return api.LibraryResult([], complete=False)
    if library.complete:
        try:
            cache.update_one(
                {"_id": cache_id},
                {
                    "$set": {
                        **key,
                        "data": library.entries,
                        "fetched_at": now,
                        "expires_at": now + timedelta(minutes=15),
                    }
                },
                upsert=True,
            )
        except Exception as error:
            logger.warning("Could not cache Kitsu watchlist: %s", type(error).__name__)
    return library


async def get_cached_kitsu_favorites(user: dict, link_id: str) -> api.LibraryResult:
    uid = str(user["uid"])
    cache = db.get_collection("user_watchlist_cache")
    key = {"uid": uid, "tracker": "kitsu", "status": "favourites", "kitsu_link_id": link_id}
    cache_id = f"kitsu:{uid}:{link_id}:favourites"
    now = datetime.now(UTC).replace(tzinfo=None)
    try:
        cached = cache.find_one({"_id": cache_id, **key, "expires_at": {"$gt": now}})
        if cached:
            return api.LibraryResult(cached["data"], complete=True)
    except Exception as error:
        logger.warning("Could not read Kitsu favorites cache: %s", type(error).__name__)

    library = await call_with_kitsu_token(
        uid,
        lambda token: api.get_favorites(token, str(user["kitsu_user_id"]), max_items=500),
        link_id=link_id,
    )
    if not kitsu_link_is_current(uid, link_id):
        return api.LibraryResult([], complete=False)
    if library.complete:
        try:
            cache.update_one(
                {"_id": cache_id},
                {
                    "$set": {
                        **key,
                        "data": library.entries,
                        "fetched_at": now,
                        "expires_at": now + timedelta(minutes=15),
                    }
                },
                upsert=True,
            )
        except Exception as error:
            logger.warning("Could not cache Kitsu favorites: %s", type(error).__name__)
    return library


async def handle_kitsu_catalog(user, user_id, catalog_type, catalog_id, filters, extras=""):
    async def respond(metas):
        response = await respond_with({"metas": metas})
        response.headers["Cache-Control"] = "private, no-store"
        return response

    if catalog_id not in KITSU_CATALOGS or not user.get("enable_catalogs", True):
        return await respond([])
    favourites = catalog_id == "kitsu_favourites"
    if favourites and (
        user.get("is_guest") or user.get("combine_watchlists")
        or (not request.args.get("preview") and catalog_id not in (user.get("catalogs") or []))
    ):
        return await respond([])
    link_id = active_kitsu_link(user)
    if link_id is None:
        return await respond([])

    status = catalog_id.removeprefix("kitsu_")
    try:
        offset = max(0, int(filters.get("skip", 0)))
    except (TypeError, ValueError):
        offset = 0
    try:
        limit = max(1, min(100, int(request.args.get("limit") or filters.get("limit") or 40)))
    except (TypeError, ValueError):
        limit = 40

    try:
        if catalog_id == "kitsu_favourites":
            library = await get_cached_kitsu_favorites(user, link_id)
        else:
            library = await get_cached_kitsu_library(user, link_id, status)
    except Exception as error:
        logger.warning("Kitsu catalog load failed: %s", type(error).__name__)
        return await respond([])

    title_lang = resolve_title_lang(user)
    entries = [entry for entry in library.entries if entry.get("anime") and entry.get("kitsu_id")]
    custom, sort_by, order = get_catalog_sorting(
        user, catalog_id, _SORT_CATEGORY.get(status, status), url_filters=filters
    )
    if is_catalog_shuffle_enabled(user, catalog_id):
        entries = shuffle_catalog_items(entries, user_id, catalog_id, lambda entry: entry["kitsu_id"])
    elif custom or not favourites:
        if not favourites:
            entries.sort(key=lambda entry: entry["kitsu_id"])
        entries = sort_watchlist_items(
            entries,
            sort_by if custom else "last_updated",
            order if custom else "desc",
            "kitsu",
            title_lang=title_lang,
        )

    metas = []
    filter_before_paging = favourites or is_catalog_dubbed_enabled(user, catalog_id)
    target_entries = entries if filter_before_paging else entries[offset : offset + limit]
    english_titles_map = {}
    if title_lang == "english" and target_entries:
        from app.lib.meta_providers import _schedule_bg
        from app.services.english_titles import bg_warm_english_titles, read_english_titles_cache

        entry_kids = [str(e["kitsu_id"]) for e in target_entries if e.get("kitsu_id")]
        cached_eng = read_english_titles_cache(entry_kids)
        english_titles_map = {k: v for k, v in cached_eng.items() if v}
        missing_eng = [kid for kid in dict.fromkeys(entry_kids) if kid not in cached_eng]
        if missing_eng:
            try:
                warm_batch = missing_eng[:50]
                _schedule_bg(lambda: bg_warm_english_titles(warm_batch))
            except (RuntimeError, Exception):
                pass
    for entry in target_entries:
        kitsu_id = entry["kitsu_id"]
        anime = entry["anime"]
        posters = anime.get("posterImage") or {}
        poster = stable_image(posters, "large", "original", "medium", "small")
        fields = extract_item_metadata_fields(entry, "kitsu")
        desc = (
            "Kitsu Favourites."
            if catalog_id == "kitsu_favourites"
            else f"Kitsu Watchlist - {KITSU_CATALOGS[catalog_id]}.\n"
            f"Progress: {entry.get('progress') or 0} / {fields['episodes'] or '?'}."
        )
        metas.append(
            {
                "id": f"kitsu:{kitsu_id}",
                "type": "movie" if str(anime.get("subtype") or "").lower() == "movie" else "series",
                "name": get_kitsu_title(anime, title_lang, kitsu_id=kitsu_id, english_titles=english_titles_map),
                "poster": poster or "",
                "kitsu_id": kitsu_id,
                "ageRating": anime.get("ageRating"),
                "nsfw": bool(anime.get("nsfw")),
                "is_adult": bool(anime.get("nsfw")) or anime.get("ageRating") == "R18",
                "description": desc,
                **fields,
            }
        )
    if favourites and user.get("hide_nsfw", True):
        metas = filter_adult_catalog_metas(metas)
    metas = await apply_catalog_dub_filter(metas, user, catalog_id)
    if filter_before_paging:
        metas = metas[offset : offset + limit]
    metas = await format_catalog_metas_async(metas, user, catalog_type, catalog_id)
    return await respond(metas if kitsu_link_is_current(str(user["uid"]), link_id) else [])

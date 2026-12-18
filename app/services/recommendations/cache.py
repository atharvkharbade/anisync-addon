import asyncio
from contextlib import nullcontext
import re
from datetime import UTC, datetime, timedelta
from hashlib import sha256
from json import dumps
from random import uniform
from time import monotonic

import httpx
from pymongo.errors import PyMongoError

from app.lib.anilist_covers import best_cover
from app.api import anilist as anilist_api
from app.lib.log import get_logger
from app.services.db import db, get_user
from app.services.db.playback_grants import source_links
from app.services.db.write_leases import claim_write_lease, release_write_lease
from app.services.recommendations.jikan_source import jikan_rebuild_budget
from app.services.recommendations.shared_cache import (
    AniListBudget,
    continuation_pages,
    degraded_reasons,
    tracking_degraded,
)
from app.services.recommendations.utils import is_proper_anime

logger = get_logger("recs")

recommendations_cache_collection = db.get_collection("recommendations_cache")
popular_fallbacks_collection = db.get_collection("popular_fallbacks")

POPULAR_FALLBACKS = []
DESCRIPTION_SCHEMA_VERSION = 1
CACHE_SCHEMA_VERSION = 4  # 4: items carry tags for Hide tags
LEGACY_DESCRIPTION_SEPARATOR = "  \n\n"
_NESTED_LEGACY_REASON = re.compile(
    r"(?:Popular trending anime you might enjoy\.|Popular community recommendation\.|"
    r"Popular [^\n.!?]+ collection\.|Franchise sequel, prequel, or spin-off\.)"
)
_background_tasks: set[asyncio.Task] = set()
_pending: dict[str, bool] = {}
POPULAR_POOL_ID = "recommendation_pool"
# 500 titles; pages after the first use the extra-pages allowance.
POPULAR_POOL_PAGES = 10
REBUILD_LEASE_SECONDS = 600
FRESH_FOR = timedelta(hours=24)
# A rebuild that ran without some AniList data is retried sooner.
DEGRADED_FRESH_FOR = timedelta(hours=1)
REBUILD_PREFERENCES = (
    "title_language", "hide_nsfw", "rec_language", "rec_year_min", "rec_year_max", "rec_popularity",
    "rec_excluded_movie_genres", "rec_excluded_series_genres", "recommendations_filter_watched",
    "rec_sorting_order", "enable_ai_recommendations", "ai_provider", "anilist_enabled", "mal_enabled",
    "simkl_enabled", "kitsu_enabled", "kitsu_link_id", "mal_id", "simkl_id",
    # Slot rows are picked so enough titles survive these.
    "excluded_genres", "excluded_tags", "excluded_keywords",
    # Top Picks and Favorites are padded past what these hide.
    "hide_unreleased_series_catalogs", "hide_unreleased_movies_catalogs",
)


# Settings the "Because you watched" rows are picked by. A change gives the rows new shows at the
# next rebuild instead of keeping ones picked for the old settings. Display settings (title
# language, sorting, AI ranking) only refresh the rows' contents.
ROTATION_PREFERENCES = (
    "hide_nsfw", "rec_year_min", "rec_year_max", "rec_popularity",
    "rec_excluded_movie_genres", "rec_excluded_series_genres", "recommendations_filter_watched",
    "anilist_enabled", "mal_enabled", "simkl_enabled", "kitsu_enabled",
    "excluded_genres", "excluded_tags", "excluded_keywords",
)
# "Refresh my rows" can be used once in this window.
MANUAL_REFRESH_COOLDOWN = timedelta(minutes=5)


def rotation_signature(user: dict) -> str:
    preferences = {key: user.get(key) for key in ROTATION_PREFERENCES}
    preferences["linked"] = [bool(user.get(key)) for key in ("mal_access_token", "anilist_token", "simkl_access_token")]
    if user.get("uid") and (links := source_links(str(user["uid"]))):
        preferences["playback_links"] = links
    return sha256(dumps(preferences, sort_keys=True, default=str).encode()).hexdigest()


def rotation_due(existing: dict, rotation: str, now: datetime) -> bool:
    """Use the full recommendation refresh window, even on early retries."""
    previous = existing.get("rotation_signature")
    if existing.get("rotate_pending") or (previous and previous != rotation):
        return True
    anchor = existing.get("last_rotated_at") or existing.get("rotate_requested_at") or existing.get("last_updated")
    return bool(anchor and now - anchor.replace(tzinfo=UTC) >= FRESH_FOR)


def request_row_refresh(user: dict, now: datetime | None = None) -> tuple[str, int]:
    """Ask for new "Because you watched" shows at the next rebuild, and start that rebuild.

    ``("started", 0)``, ``("cooldown", seconds_left)`` or ``("off", 0)`` when recommendations are off.
    """
    if user.get("is_guest") or not user.get("enable_recommendations", False):
        return "off", 0
    uid = str(user["uid"])
    now = now or datetime.now(UTC)
    # Claim the window atomically so two clicks can't both start a rebuild.
    claimed = recommendations_cache_collection.update_one(
        {"uid": uid, "$or": [
            {"manual_refresh_at": {"$exists": False}},
            {"manual_refresh_at": None},
            {"manual_refresh_at": {"$lte": now - MANUAL_REFRESH_COOLDOWN}},
        ]},
        {"$set": {"manual_refresh_at": now, "rotate_pending": True}},
    )
    if not claimed.matched_count:
        current = recommendations_cache_collection.find_one({"uid": uid}, {"manual_refresh_at": 1})
        last = current.get("manual_refresh_at") if current else None
        if isinstance(last, datetime):
            last = last.replace(tzinfo=UTC)
            return "cooldown", max(1, int((last + MANUAL_REFRESH_COOLDOWN - now).total_seconds()))
        # No rows yet: the first rebuild picks them, nothing to rotate.
    trigger_recommendation_update_background(uid, force=True)
    return "started", 0


def get_cached_recommendations(user_id: str) -> dict | None:
    cache = recommendations_cache_collection.find_one({"uid": user_id})
    if not cache or not any(key in cache for key in ("rec_items", "loved_items", "liked_items", "slot_map")):
        return None
    if (cache.get("schema_version") or 0) < DESCRIPTION_SCHEMA_VERSION:
        return {
            **cache,
            **{
                key: [sanitize_legacy_description(item) for item in items]
                for key, items in cache.items()
                if key.endswith("_items") and isinstance(items, list)
            },
        }
    return cache


def sanitize_legacy_description(item: dict) -> dict:
    if item.get("synopsis"):
        return {**item, "description": item["synopsis"]}
    description = (item.get("description") or "").partition(LEGACY_DESCRIPTION_SEPARATOR)[2]
    if _NESTED_LEGACY_REASON.fullmatch(description):
        description = ""
    return {**item, "description": description}


def recommendation_signature(user: dict) -> str:
    from app.services.recommendations.playback_history import PLAYBACK_HISTORY_VERSION
    from app.services.recommendations.slots import visible_slot_ids
    from app.services.recommendations.themes import visible_theme_ids
    preferences = {key: user.get(key) for key in REBUILD_PREFERENCES}
    preferences["visible_slots"] = visible_slot_ids(user)
    if themes := visible_theme_ids(user):
        preferences["visible_themes"] = themes
    preferences["linked"] = [
        bool(user.get(key)) for key in ("mal_access_token", "anilist_token", "simkl_access_token", "gemini_api_key", "deepseek_api_key")
    ]
    if user.get("uid") and (links := source_links(str(user["uid"]))):
        preferences["playback_links"] = links
        preferences["playback_history_version"] = PLAYBACK_HISTORY_VERSION
    return sha256(dumps(preferences, sort_keys=True, default=str).encode()).hexdigest()


def is_fresh(cache: dict | None, *, schema_version: int = CACHE_SCHEMA_VERSION, signature: str | None = None) -> bool:
    if not cache or (cache.get("schema_version") or 0) < schema_version:
        return False
    if cache.get("rotate_pending"):
        return False
    if signature is not None and cache.get("settings_signature") != signature:
        return False
    last_updated = cache.get("last_updated")
    window = DEGRADED_FRESH_FOR if cache.get("degraded") else FRESH_FOR
    return bool(last_updated and datetime.now(UTC) - last_updated.replace(tzinfo=UTC) < window)


def publish_recommendations(
    uid: str, owner: str, fields: dict, *, conditions: dict | None = None, remove_fields: tuple[str, ...] = (),
) -> bool:
    now = datetime.now(UTC)
    update = {"$set": {**fields, "last_updated": now, "expires_at": now + timedelta(days=30)}}
    if remove_fields:
        update["$unset"] = dict.fromkeys(remove_fields, "")
    result = recommendations_cache_collection.update_one(
        {"uid": uid, "lease_owner": owner, "lease_until": {"$gt": now}, **(conditions or {})}, update,
    )
    return bool(result.matched_count)


def get_popular_fallbacks() -> list[dict]:
    """Retrieve fallback list from database cache, or fallback to the static list if empty."""
    try:
        snapshot = popular_fallbacks_collection.find_one({"_id": POPULAR_POOL_ID})
        if snapshot is not None:
            return snapshot["items"]
        cached = list(popular_fallbacks_collection.find({}, {"_id": 0}))
        if cached and len(cached) >= 15:
            return cached
    except Exception as e:
        logger.error("Failed to read popular fallbacks from MongoDB: %s", e)
    return POPULAR_FALLBACKS


async def update_popular_fallbacks_cache():
    """Fetch the most popular anime from AniList (up to 500) and cache them in MongoDB."""
    query = """
    query ($page: Int) {
      Page(page: $page, perPage: 50) {
        pageInfo { hasNextPage }
        media(type: ANIME, sort: POPULARITY_DESC, isAdult: false) {
          id
          idMal
          status
          format
          duration
          episodes
          averageScore
          genres
          tags {
            name
            rank
          }
          isAdult
          popularity
          startDate {
            year
          }
          title {
            english
            romaji
            native
            userPreferred
          }
          coverImage {
            large
          }
          bannerImage
          description
        }
      }
    }
    """
    try:
        logger.debug("Updating popular fallbacks cache from AniList...")
        data = []
        # One shared pool for everyone, so read deep: heavy watchers have seen the top few hundred.
        for page in range(1, POPULAR_POOL_PAGES + 1):
            try:
                with continuation_pages() if page > 1 else nullcontext():
                    res = await anilist_api._gql(None, query, {"page": page})
            except (anilist_api.AnilistRecommendationDeferred, httpx.HTTPError):
                if not data:
                    raise
                break
            page_data = (res.get("data") or {}).get("Page") or {}
            data.extend(page_data.get("media") or [])
            if not (page_data.get("pageInfo") or {}).get("hasNextPage"):
                break
        if data:
            from app.routes.catalog.sorting.content_filters import anilist_tags

            new_items = []
            for media in data:
                if media.get("status") == "NOT_YET_RELEASED":
                    continue
                # Exclude OVA, SPECIAL, MUSIC, TV_SHORT from popular fallbacks and short durations (<= 5 minutes)
                m_format = media.get("format")
                duration = media.get("duration")
                if m_format in ["OVA", "SPECIAL", "MUSIC", "TV_SHORT"]:
                    continue
                if duration is not None and duration <= 5:
                    continue
                mal_id = media.get("idMal")
                item_id = f"mal:{mal_id}" if mal_id else f"anilist:{media.get('id')}"
                item_type = "movie" if m_format == "MOVIE" else "series"
                title_pref = media.get("title", {})
                name = title_pref.get("english") or title_pref.get("userPreferred") or title_pref.get("romaji")
                if not is_proper_anime(name):
                    continue
                poster = best_cover(media.get("coverImage"))
                desc = media.get("description") or ""
                desc = re.sub("<[^<]+?>", "", desc)
                desc = desc[:150] + "..." if len(desc) > 150 else desc
                desc = desc.replace("\n", " ").replace("  ", " ").strip()
                avg_sc = media.get("averageScore") or 0
                sc_val = round((avg_sc / 10.0 if avg_sc > 10 else float(avg_sc)), 1) if avg_sc else 0.0
                new_items.append({
                    "id": item_id,
                    "type": item_type,
                    "name": name,
                    "title_obj": title_pref,
                    "poster": poster,
                    "poster_al": poster,
                    "background": media.get("bannerImage"),
                    "anilist_id": str(media.get("id")),
                    "mal_id": str(mal_id) if mal_id else None,
                    "score": sc_val,
                    "year": int((media.get("startDate") or {}).get("year") or 0),
                    "episodes": int(media.get("episodes") or 0),
                    "popularity": int(media.get("popularity") or 0),
                    "description": desc,
                    "genres": media.get("genres"),
                    "tags": anilist_tags(media.get("tags")),
                    "is_adult": media.get("isAdult") is True,
                    "adult_known": isinstance(media.get("isAdult"), bool),
                    "format": m_format,
                    "duration": duration,
                    "status": media.get("status"),
                })
            if new_items:
                _save_popular_pool(new_items)
                logger.debug("Successfully cached %d popular fallbacks from AniList.", len(new_items))
                return
        logger.warning("AniList returned empty data for popular fallbacks, attempting Jikan fallback...")
    except anilist_api.AnilistRecommendationDeferred:
        raise
    except Exception as e:
        logger.error("Failed to update popular fallbacks cache from AniList: %s, trying Jikan...", e)

    try:
        from app.api.jikan import get_top_anime
        from app.services.db import get_cached_ids_by_mal_bulk

        jikan_top = await get_top_anime(type_filter="tv", page=1)
        if jikan_top:
            fallback_mids = [str(item.get("mal_id")) for item in jikan_top[:40] if item.get("mal_id")]
            fallback_id_map = get_cached_ids_by_mal_bulk(fallback_mids)

            new_items = []
            for item in jikan_top[:40]:
                mal_id = item.get("mal_id")
                name = item.get("title_english") or item.get("title") or "Unknown Anime"
                desc = item.get("synopsis") or ""
                desc = re.sub("<[^<]+?>", "", desc)
                desc = desc[:150] + "..." if len(desc) > 150 else desc
                desc = desc.replace("\n", " ").replace("  ", " ").strip()
                images = item.get("images", {}).get("jpg", {})
                poster = images.get("large_image_url") or images.get("image_url") or ""
                if mal_id:
                    c_doc = fallback_id_map.get(str(mal_id))
                    aid = str(c_doc["anilist_id"]) if c_doc and c_doc.get("anilist_id") else None
                    new_items.append({
                        "id": f"mal:{mal_id}",
                        "type": "movie" if item.get("type") == "Movie" else "series",
                        "name": name,
                        "poster": poster,
                        "poster_mal": poster,
                        "mal_id": str(mal_id),
                        "anilist_id": aid,
                        "score": round(float(item.get("score") or 0.0), 1),
                        "year": int(item.get("year") or ((item.get("aired") or {}).get("prop") or {}).get("from", {}).get("year") or 0),
                        "episodes": int(item.get("episodes") or 0),
                        "popularity": int(item.get("popularity") or 0),
                        "description": desc,
                        "genres": [genre["name"] for genre in item.get("genres", []) if genre.get("name")],
                        "is_adult": (item.get("rating") or "").startswith("Rx"),
                        "adult_known": bool(item.get("rating")),
                        "popularity_source": "mal",
                        "format": (item.get("type") or "").upper(),
                        "status": "NOT_YET_RELEASED" if (item.get("status") or "").casefold() == "not yet aired" else None,
                    })
            if new_items:
                _save_popular_pool(new_items)
                logger.debug("Successfully cached %d popular fallbacks from Jikan API.", len(new_items))
    except Exception as ex:
        logger.error("Failed to update popular fallbacks from Jikan fallback: %s", ex)


def _save_popular_pool(items: list[dict]) -> None:
    popular_fallbacks_collection.replace_one(
        {"_id": POPULAR_POOL_ID},
        {"_id": POPULAR_POOL_ID, "items": items, "updated_at": datetime.now(UTC)},
        upsert=True,
    )


async def _refresh_popular_fallbacks() -> None:
    key = "recommendations:popular_fallbacks"
    owner = claim_write_lease(key, duration=REBUILD_LEASE_SECONDS)
    if owner is None:
        return
    budget_token = anilist_api.recommendation_attempt_budget.set(AniListBudget())
    try:
        cutoff = datetime.now(UTC) - FRESH_FOR
        if not popular_fallbacks_collection.find_one({"_id": POPULAR_POOL_ID, "updated_at": {"$gt": cutoff}}):
            await update_popular_fallbacks_cache()
    finally:
        anilist_api.recommendation_attempt_budget.reset(budget_token)
        release_write_lease(key, owner)


async def popular_fallbacks_loop():
    """Refresh the shared fallback pool when its last successful update is a day old."""
    await asyncio.sleep(5 + uniform(0, 15))
    while True:
        try:
            await _refresh_popular_fallbacks()
        except anilist_api.AnilistRecommendationDeferred:
            logger.debug("Popular fallback refresh deferred")
        except Exception:
            logger.exception("Error in popular fallbacks loop")
        await asyncio.sleep(3600)


def trigger_popular_fallbacks_update_background():
    task = asyncio.create_task(popular_fallbacks_loop())
    _background_tasks.add(task)
    task.add_done_callback(_background_tasks.discard)


async def update_recommendations_cache(user_id: str, force: bool = False):
    user = get_user(user_id, provision_guest=False)
    if not user or user.get("is_guest") or not user.get("enable_recommendations", False):
        return
    uid = str(user["uid"])
    collection = recommendations_cache_collection
    # Standalone Stremio/Nuvio uids share a prefix; take the reference from the hashed part.
    short = uid.removeprefix("stremio_").removeprefix("nuvio_")
    uid_ref = short[:4] if len(short) > 4 else "…"
    try:
        owner = claim_write_lease(uid, duration=REBUILD_LEASE_SECONDS, collection=collection, key_field="uid")
    except PyMongoError:
        logger.warning("Recommendation lease unavailable uid_ref=%s", uid_ref)
        return
    if owner is None:
        return

    budget = AniListBudget()
    budget_token = anilist_api.recommendation_attempt_budget.set(budget)
    started_at = monotonic()
    counts = {}
    outcome = None
    degraded = []
    try:
        from app.services.recommendations.engine import _update_recommendations_cache_impl

        with tracking_degraded(), jikan_rebuild_budget():
            counts = await _update_recommendations_cache_impl(uid, force, lease_owner=owner)
            degraded = degraded_reasons()
        if counts is not None:
            outcome = "published" if counts else "superseded"
    except (anilist_api.AnilistRecommendationDeferred, httpx.HTTPError):
        outcome = "deferred"
    except Exception:
        outcome = "failed"
        logger.exception("Unexpected recommendation rebuild failure")
    finally:
        anilist_api.recommendation_attempt_budget.reset(budget_token)
        try:
            release_write_lease(uid, owner, collection=collection, key_field="uid")
        except PyMongoError:
            logger.warning("Recommendation lease release failed uid_ref=%s", uid_ref)
        if outcome:
            logger.info(
                "Rebuild %s uid_ref=%s duration_ms=%d AniList_attempts=%d+%d_paged cache_hits=%d/%d "
                "degraded=%s row_counts=%s",
                outcome, uid_ref, (monotonic() - started_at) * 1000, budget.attempts, budget.continuation_attempts,
                budget.hits, budget.lookups, ",".join(degraded) or "no", counts,
            )
    if outcome == "published":
        from app.services.stremio_catalog_push import request_push

        request_push(uid, recommendations=True)


async def _update_after_jitter(uid: str) -> None:
    try:
        await asyncio.sleep(uniform(0, 15))
    except asyncio.CancelledError:
        _pending.pop(uid, None)
        raise
    await update_recommendations_cache(uid, force=_pending.pop(uid))


def trigger_recommendation_update_background(user_id: str, force: bool = False):
    try:
        user = get_user(user_id, provision_guest=False)
        if not user or user.get("is_guest") or not user.get("enable_recommendations", False):
            return
        uid = str(user["uid"])
        if uid in _pending:
            _pending[uid] |= force
            return
        if not force:
            cached = recommendations_cache_collection.find_one(
                {"uid": uid},
                {"last_updated": 1, "schema_version": 1, "settings_signature": 1, "degraded": 1, "rotate_pending": 1},
            )
            if is_fresh(cached, signature=recommendation_signature(user)):
                return
        _pending[uid] = force
        task = asyncio.create_task(_update_after_jitter(uid))
        _background_tasks.add(task)
        task.add_done_callback(_background_tasks.discard)
    except PyMongoError as exc:
        logger.warning("Failed to schedule recommendation update: %s", type(exc).__name__)
        return

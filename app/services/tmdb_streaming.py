"""TMDB watch-provider discovery and batched AniList filter enrichment."""

from __future__ import annotations

import asyncio
import re
from datetime import UTC, datetime, timedelta

from pymongo import UpdateOne

from app.api import anilist as anilist_api
from app.lib.log import get_logger
from app.routes.catalog.sorting.content_filters import anilist_start_date, anilist_tags
from app.services.db import db
from app.services.db.write_leases import claim_write_lease, release_write_lease
from app.services.http import get_client
from app.services.recommendations.shared_cache import AniListBudget
from app.services.tmdb import normalize_content_region
from config import Config

logger = get_logger("catalog")

PROVIDER_CACHE_TTL_HOURS = 24
PROVIDER_AVAILABILITY_TTL_DAYS = 30
DISCOVER_CACHE_TTL_HOURS = 12
ENRICH_FRESH_HOURS = 12
ENRICH_PURGE_DAYS = 7
DISCOVER_MAX_PAGES = 5
DISCOVER_MAX_TITLES = 100
ANILIST_BATCH_SIZE = 50
_YEAR_RE = re.compile(r"^([0-9]{4})")
_TAG_RE = re.compile(r"<[^>]+>")
_AVAILABILITY_SEM = asyncio.Semaphore(3)
_availability_inflight: dict[tuple[str, str], asyncio.Task] = {}

_ENRICHMENT_QUERY = """
query ($ids: [Int], $malIds: [Int]) {
  Page(page: 1, perPage: 50) {
    media(id_in: $ids, idMal_in: $malIds, type: ANIME) {
      id
      idMal
      title { romaji english native userPreferred }
      genres
      tags { name rank }
      description
      startDate { year month day }
      isAdult
    }
  }
}
"""


def has_tmdb_credentials() -> bool:
    """Return True when TMDB API credentials are configured."""
    return bool(Config.TMDB_READ_TOKEN or Config.TMDB_API_KEY)


def _now_naive_utc() -> datetime:
    return datetime.now(UTC).replace(tzinfo=None)


def _as_naive_utc(value) -> datetime | None:
    if not isinstance(value, datetime):
        return None
    if value.tzinfo is not None:
        return value.astimezone(UTC).replace(tzinfo=None)
    return value


def _tmdb_auth() -> tuple[dict[str, str], dict[str, str]]:
    token, key = Config.TMDB_READ_TOKEN, Config.TMDB_API_KEY
    if token:
        return {"Authorization": f"Bearer {token}"}, {}
    return {}, {"api_key": key}


async def _tmdb_get_json(path: str, params: dict) -> dict:
    headers, auth_params = _tmdb_auth()
    merged = {**params, **auth_params}
    resp = await get_client().get(
        f"https://api.themoviedb.org/3{path}",
        headers=headers,
        params=merged,
        timeout=10,
    )
    resp.raise_for_status()
    data = resp.json()
    return data if isinstance(data, dict) else {}


def _sort_providers(raw_results: list, region: str) -> list[dict]:
    items = []
    for row in raw_results:
        if not isinstance(row, dict):
            continue
        pid = row.get("provider_id")
        name = str(row.get("provider_name") or "").strip()
        if type(pid) is not int or pid <= 0 or not name:
            continue
        priorities = row.get("display_priorities")
        reg_prio = priorities.get(region) if isinstance(priorities, dict) else None
        prio = reg_prio if type(reg_prio) is int else row.get("display_priority")
        order = prio if type(prio) is int else 9999
        items.append(
            {
                "provider_id": pid,
                "provider_name": name,
                "display_priority": order,
                "logo_path": str(row.get("logo_path") or ""),
            }
        )
    items.sort(key=lambda item: (item["display_priority"], item["provider_name"].lower(), item["provider_id"]))
    return items


def _merge_provider_lists(series_p: list[dict], movie_p: list[dict]) -> list[dict]:
    merged: dict[int, dict] = {}
    for item in (*series_p, *movie_p):
        pid = item.get("provider_id")
        if type(pid) is not int:
            continue
        existing = merged.get(pid)
        if existing is None or item.get("display_priority", 9999) < existing.get("display_priority", 9999):
            merged[pid] = dict(item)
    items = list(merged.values())
    items.sort(key=lambda item: (item["display_priority"], item["provider_name"].lower(), item["provider_id"]))
    return items


async def get_tmdb_watch_providers(media: str, region: str | None) -> list[dict]:
    """Fetch TMDB watch providers for media ('series'|'movie'|'both') and region, cached 24h."""
    if media not in ("series", "movie", "both"):
        raise ValueError("Media type must be series, movie, or both.")
    if not has_tmdb_credentials():
        return []
    if media == "both":
        series_p, movie_p = await asyncio.gather(
            get_tmdb_watch_providers("series", region),
            get_tmdb_watch_providers("movie", region),
        )
        return _merge_provider_lists(series_p, movie_p)

    norm_region = normalize_content_region(region)
    now = _now_naive_utc()
    col = db.get_collection("tmdb_providers_cache")
    try:
        cached = col.find_one({"media": media, "region": norm_region})
        expiry = _as_naive_utc(cached.get("expires_at")) if cached else None
        if cached and expiry and expiry > now and isinstance(cached.get("providers"), list):
            return list(cached["providers"])
    except Exception as exc:
        logger.warning("Failed to read tmdb_providers_cache: %s", type(exc).__name__)

    tmdb_media = "tv" if media == "series" else "movie"
    payload = await _tmdb_get_json(f"/watch/providers/{tmdb_media}", {"watch_region": norm_region})
    providers = _sort_providers(payload.get("results") or [], norm_region)
    try:
        col.update_one(
            {"media": media, "region": norm_region},
            {
                "$set": {
                    "media": media,
                    "region": norm_region,
                    "providers": providers,
                    "fetched_at": now,
                    "expires_at": now + timedelta(hours=PROVIDER_CACHE_TTL_HOURS),
                }
            },
            upsert=True,
        )
    except Exception as exc:
        logger.warning("Failed to write tmdb_providers_cache: %s", type(exc).__name__)
    return providers


def _adapt_discover_row(row: dict, media: str) -> dict | None:
    tmdb_id = row.get("id")
    if type(tmdb_id) is not int or tmdb_id <= 0:
        return None
    title = (
        row.get("name")
        if media == "series"
        else row.get("title")
    ) or row.get("original_name") or row.get("original_title") or "Unknown"
    poster_path = row.get("poster_path")
    poster = f"https://image.tmdb.org/t/p/w500{poster_path}" if isinstance(poster_path, str) and poster_path.startswith("/") else ""
    date_str = str(row.get("first_air_date" if media == "series" else "release_date") or "")
    year_match = _YEAR_RE.match(date_str)
    year = int(year_match.group(1)) if year_match else 0
    return {
        "id": tmdb_id,
        "tmdb_id": tmdb_id,
        "mediatype": "tv" if media == "series" else "movie",
        "title": str(title),
        "poster": poster,
        "year": year,
        "adult": bool(row.get("adult")),
    }


def _discover_params(provider_id: int, media: str, norm_region: str) -> tuple[str, dict]:
    endpoint = "/discover/tv" if media == "series" else "/discover/movie"
    params = {
        "with_watch_providers": str(provider_id),
        "watch_region": norm_region,
        "with_watch_monetization_types": "flatrate|free|ads",
        "with_genres": "16",
        "sort_by": "popularity.desc",
    }
    if media == "series":
        params["with_origin_country"] = "JP"
    else:
        params["with_original_language"] = "ja"
    return endpoint, params


async def _probe_provider_empty(provider_id: int, media: str, norm_region: str) -> bool | None:
    """Return True if TMDB confirms 0 Japanese animation titles, False if >=1, None on error."""
    now = _now_naive_utc()
    try:
        disc_col = db.get_collection("tmdb_discover_cache")
        cached = disc_col.find_one({"provider_id": provider_id, "media": media, "region": norm_region})
        expiry = _as_naive_utc(cached.get("expires_at")) if cached else None
        if cached and expiry and expiry > now and isinstance(cached.get("items"), list):
            return len(cached["items"]) == 0
    except Exception:
        pass

    endpoint, base_params = _discover_params(provider_id, media, norm_region)
    try:
        async with _AVAILABILITY_SEM:
            data = await _tmdb_get_json(endpoint, {**base_params, "page": 1})
    except Exception:
        return None

    results = data.get("results")
    total_results = data.get("total_results")
    if isinstance(results, list) and len(results) > 0:
        return False
    if isinstance(results, list) and len(results) == 0 and type(total_results) is int and total_results == 0:
        return True
    if type(total_results) is int and total_results > 0:
        return False
    return None


async def _scan_empty_providers(media: str, norm_region: str, providers: list[dict]) -> set[int]:
    pids = [p["provider_id"] for p in providers if type(p.get("provider_id")) is int]
    if not pids:
        return set()
    lease_key = f"tmdb-avail:{media}:{norm_region}"
    try:
        owner = claim_write_lease(lease_key, duration=60, database=db)
    except Exception:
        owner = None
    if owner is None:
        return set()
    try:
        outcomes = await asyncio.gather(*(_probe_provider_empty(pid, media, norm_region) for pid in pids))
        empty_ids = {pid for pid, outcome in zip(pids, outcomes) if outcome is True}
        error_count = sum(1 for outcome in outcomes if outcome is None)

        # Skip caching if >20% (or any in small <5 sets) failed so temporary TMDB errors retry later.
        if error_count * 5 <= len(pids) and error_count < len(pids):
            now = _now_naive_utc()
            try:
                col = db.get_collection("tmdb_provider_availability_cache")
                col.update_one(
                    {"media": media, "region": norm_region},
                    {
                        "$set": {
                            "media": media,
                            "region": norm_region,
                            "empty_provider_ids": sorted(empty_ids),
                            "checked_at": now,
                            "expires_at": now + timedelta(days=PROVIDER_AVAILABILITY_TTL_DAYS),
                        }
                    },
                    upsert=True,
                )
            except Exception as exc:
                logger.warning("Failed to write tmdb_provider_availability_cache: %s", type(exc).__name__)
        return empty_ids
    finally:
        try:
            release_write_lease(lease_key, owner, database=db)
        except Exception:
            pass


async def get_nonempty_tmdb_watch_providers(
    media: str,
    region: str | None,
    *,
    wait_seconds: float = 2.5,
) -> list[dict]:
    """Return TMDB watch providers excluding those confirmed to have 0 anime (cached 30d)."""
    if media not in ("series", "movie", "both"):
        raise ValueError("Media type must be series, movie, or both.")
    if not has_tmdb_credentials():
        return []
    if media == "both":
        series_p, movie_p = await asyncio.gather(
            get_nonempty_tmdb_watch_providers("series", region, wait_seconds=wait_seconds),
            get_nonempty_tmdb_watch_providers("movie", region, wait_seconds=wait_seconds),
        )
        return _merge_provider_lists(series_p, movie_p)

    norm_region = normalize_content_region(region)
    providers = await get_tmdb_watch_providers(media, norm_region)
    if not providers:
        return []

    now = _now_naive_utc()
    col = db.get_collection("tmdb_provider_availability_cache")
    try:
        cached = col.find_one({"media": media, "region": norm_region})
        expiry = _as_naive_utc(cached.get("expires_at")) if cached else None
        if cached and expiry and expiry > now and isinstance(cached.get("empty_provider_ids"), list):
            empty_set = {pid for pid in cached["empty_provider_ids"] if type(pid) is int}
            return [p for p in providers if p.get("provider_id") not in empty_set]
    except Exception as exc:
        logger.warning("Failed to read tmdb_provider_availability_cache: %s", type(exc).__name__)

    key = (media, norm_region)
    task = _availability_inflight.get(key)
    if task is None or task.done():
        task = asyncio.create_task(_scan_empty_providers(media, norm_region, providers))
        _availability_inflight[key] = task

        def _cleanup(done_task: asyncio.Task, _key: tuple[str, str] = key) -> None:
            if _availability_inflight.get(_key) is done_task:
                _availability_inflight.pop(_key, None)
            if not done_task.cancelled():
                done_task.exception()

        task.add_done_callback(_cleanup)

    done, _ = await asyncio.wait({task}, timeout=wait_seconds)
    if task in done and not task.cancelled() and task.exception() is None:
        empty_set = task.result()
        return [p for p in providers if p.get("provider_id") not in empty_set]
    return providers


async def discover_tmdb_streaming_titles(provider_id: int, media: str, region: str | None) -> list[dict]:
    """Discover up to 5 pages of Japanese animation on a provider in a region, cached 12h."""
    if media not in ("series", "movie", "both") or not has_tmdb_credentials():
        return []
    if media == "both":
        series_items, movie_items = await asyncio.gather(
            discover_tmdb_streaming_titles(provider_id, "series", region),
            discover_tmdb_streaming_titles(provider_id, "movie", region),
        )
        combined: list[dict] = []
        max_len = max(len(series_items), len(movie_items))
        for idx in range(max_len):
            if idx < len(series_items):
                combined.append(series_items[idx])
            if idx < len(movie_items):
                combined.append(movie_items[idx])
        return combined
    norm_region = normalize_content_region(region)
    now = _now_naive_utc()
    col = db.get_collection("tmdb_discover_cache")
    try:
        cached = col.find_one({"provider_id": provider_id, "media": media, "region": norm_region})
        expiry = _as_naive_utc(cached.get("expires_at")) if cached else None
        if cached and expiry and expiry > now and isinstance(cached.get("items"), list):
            return list(cached["items"])
    except Exception as exc:
        logger.warning("Failed to read tmdb_discover_cache: %s", type(exc).__name__)

    endpoint = "/discover/tv" if media == "series" else "/discover/movie"
    base_params = {
        "with_watch_providers": str(provider_id),
        "watch_region": norm_region,
        "with_watch_monetization_types": "flatrate|free|ads",
        "with_genres": "16",
        "sort_by": "popularity.desc",
    }
    if media == "series":
        base_params["with_origin_country"] = "JP"
    else:
        base_params["with_original_language"] = "ja"

    items: list[dict] = []
    seen_ids: set[int] = set()
    total_pages = 1
    page = 1
    while page <= min(DISCOVER_MAX_PAGES, total_pages) and len(items) < DISCOVER_MAX_TITLES:
        data = await _tmdb_get_json(endpoint, {**base_params, "page": page})
        raw_total = data.get("total_pages")
        if type(raw_total) is int and raw_total > 0:
            total_pages = raw_total
        results = data.get("results") or []
        if not results:
            break
        for row in results:
            if not isinstance(row, dict):
                continue
            adapted = _adapt_discover_row(row, media)
            if not adapted or adapted["tmdb_id"] in seen_ids:
                continue
            seen_ids.add(adapted["tmdb_id"])
            items.append(adapted)
            if len(items) >= DISCOVER_MAX_TITLES:
                break
        page += 1

    try:
        col.update_one(
            {"provider_id": provider_id, "media": media, "region": norm_region},
            {
                "$set": {
                    "provider_id": provider_id,
                    "media": media,
                    "region": norm_region,
                    "items": items,
                    "fetched_at": now,
                    "expires_at": now + timedelta(hours=DISCOVER_CACHE_TTL_HOURS),
                }
            },
            upsert=True,
        )
    except Exception as exc:
        logger.warning("Failed to write tmdb_discover_cache: %s", type(exc).__name__)
    return items


def _clean_enrichment_media(item: dict) -> dict:
    raw_desc = item.get("description") or ""
    clean_desc = _TAG_RE.sub("", raw_desc)
    return {
        "id": item.get("id"),
        "idMal": item.get("idMal"),
        "title": item.get("title") if isinstance(item.get("title"), dict) else {},
        "genres": item.get("genres") or [],
        "tags": anilist_tags(item.get("tags")),
        "description": clean_desc,
        "start_date": anilist_start_date(item.get("startDate")),
        "isAdult": bool(item.get("isAdult")),
    }


def _card_lookup_key(meta: dict) -> tuple[str, str, int] | None:
    al_raw = str(meta.get("anilist_id") or "").strip()
    if al_raw.isascii() and al_raw.isdecimal() and len(al_raw) <= 12 and int(al_raw) > 0:
        al_num = int(al_raw)
        return f"al:{al_num}", "al", al_num
    mal_raw = str(meta.get("mal_id") or "").strip()
    if mal_raw.isascii() and mal_raw.isdecimal() and len(mal_raw) <= 12 and int(mal_raw) > 0:
        mal_num = int(mal_raw)
        return f"mal:{mal_num}", "mal", mal_num
    return None


async def _fetch_anilist_enrichment_batch(ids: list[int], *, by_mal: bool) -> dict[int, dict]:
    variables = {"malIds": ids} if by_mal else {"ids": ids}
    response = await anilist_api._gql(None, _ENRICHMENT_QUERY, variables)
    page = (response.get("data") or {}).get("Page") if isinstance(response, dict) else None
    if (
        not isinstance(response, dict)
        or response.get("errors")
        or not isinstance(page, dict)
        or not isinstance(page.get("media"), list)
    ):
        raise anilist_api.AnilistRecommendationDeferred("Incomplete AniList enrichment response")
    field = "idMal" if by_mal else "id"
    found: dict[int, dict] = {}
    for item in page["media"]:
        if isinstance(item, dict) and item.get(field):
            found[int(item[field])] = _clean_enrichment_media(item)
    return found


def _write_enrichment_batch(col, entries: list[tuple[dict, dict]]) -> None:
    if not entries:
        return
    try:
        ops = [UpdateOne(filt, update, upsert=True) for filt, update in entries]
        col.bulk_write(ops, ordered=False)
    except TypeError:
        for filt, update in entries:
            col.update_one(filt, update, upsert=True)
    except Exception as exc:
        logger.warning("Failed to write tmdb_anilist_enrichment_cache: %s", type(exc).__name__)


async def enrich_tmdb_metas_with_anilist(metas: list[dict]) -> tuple[list[dict], bool, bool]:
    """Fill genres, tags, description, start_date, and isAdult via batched AniList lookups.

    Returns (enriched_metas, used_degraded_cache, fatal_incomplete).
    """
    if not metas:
        return [], False, False

    lookup_map: dict[int, tuple[str, str, int]] = {}
    all_keys: list[str] = []
    for idx, meta in enumerate(metas):
        info = _card_lookup_key(meta)
        if info is not None:
            lookup_map[idx] = info
            if info[0] not in all_keys:
                all_keys.append(info[0])

    if not all_keys:
        return [dict(m) for m in metas], False, False

    now = _now_naive_utc()
    col = db.get_collection("tmdb_anilist_enrichment_cache")
    fresh: dict[str, dict | None] = {}
    last_good: dict[str, dict | None] = {}

    try:
        for doc in col.find({"key": {"$in": all_keys}}):
            if not isinstance(doc, dict) or not doc.get("key"):
                continue
            purge_at = _as_naive_utc(doc.get("purge_at"))
            if purge_at is not None and purge_at <= now:
                continue
            key = doc["key"]
            payload = doc.get("data") if doc.get("found") else None
            expiry = _as_naive_utc(doc.get("expires_at"))
            # Entries from before titles were stored are refetched once, so title language applies.
            if expiry is not None and expiry > now and not (isinstance(payload, dict) and "title" not in payload):
                fresh[key] = payload
            else:
                last_good[key] = payload
    except Exception as exc:
        logger.warning("Failed to read tmdb_anilist_enrichment_cache: %s", type(exc).__name__)

    refresh_al: list[int] = []
    refresh_mal: list[int] = []
    seen_refresh: set[str] = set()
    for _idx, (key, id_kind, num_id) in lookup_map.items():
        if key in fresh or key in seen_refresh:
            continue
        seen_refresh.add(key)
        if id_kind == "al":
            refresh_al.append(num_id)
        else:
            refresh_mal.append(num_id)

    resolved: dict[str, dict | None] = dict(fresh)
    failed_keys: list[str] = []

    token = None
    if anilist_api.recommendation_attempt_budget.get() is None:
        token = anilist_api.recommendation_attempt_budget.set(AniListBudget())

    try:
        batches: list[tuple[bool, list[int]]] = [
            (False, refresh_al[start : start + ANILIST_BATCH_SIZE])
            for start in range(0, len(refresh_al), ANILIST_BATCH_SIZE)
        ] + [
            (True, refresh_mal[start : start + ANILIST_BATCH_SIZE])
            for start in range(0, len(refresh_mal), ANILIST_BATCH_SIZE)
        ]
        for idx, (by_mal, batch_ids) in enumerate(batches):
            prefix = "mal" if by_mal else "al"
            try:
                found = await _fetch_anilist_enrichment_batch(batch_ids, by_mal=by_mal)
            except Exception as exc:
                logger.warning("AniList TMDB enrichment batch failed: %s", type(exc).__name__)
                for rem_mal, rem_ids in batches[idx:]:
                    rem_prefix = "mal" if rem_mal else "al"
                    failed_keys.extend(f"{rem_prefix}:{nid}" for nid in rem_ids)
                break

            expires_at = now + timedelta(hours=ENRICH_FRESH_HOURS)
            purge_at = now + timedelta(days=ENRICH_PURGE_DAYS)
            batch_entries: list[tuple[dict, dict]] = []
            for nid in batch_ids:
                k = f"{prefix}:{nid}"
                media_data = found.get(nid)
                resolved[k] = media_data
                batch_entries.append((
                    {"key": k},
                    {
                        "$set": {
                            "key": k,
                            "found": media_data is not None,
                            "data": media_data,
                            "fetched_at": now,
                            "expires_at": expires_at,
                            "purge_at": purge_at,
                        }
                    },
                ))
            _write_enrichment_batch(col, batch_entries)
    finally:
        if token is not None:
            anilist_api.recommendation_attempt_budget.reset(token)

    used_stale = False
    for k in failed_keys:
        if k in last_good:
            resolved[k] = last_good[k]
            used_stale = True
        else:
            return [], True, True

    enriched: list[dict] = []
    for idx, meta in enumerate(metas):
        item = dict(meta)
        info = lookup_map.get(idx)
        data = resolved.get(info[0]) if info else None
        if isinstance(data, dict):
            item["genres"] = data.get("genres") or []
            item["tags"] = data.get("tags") or []
            if data.get("title"):
                # Lets the catalog show the user's title language, as AniList-backed rows do.
                item["title_obj"] = data["title"]
            item["description"] = data.get("description") or ""
            if data.get("start_date"):
                item["start_date"] = data["start_date"]
            item["isAdult"] = bool(item.get("isAdult")) or bool(data.get("isAdult"))
        enriched.append(item)

    return enriched, used_stale, False


def _ensure_enrichment_indexes() -> None:
    """Explicit helper (mirrored in db.connection) for testing TTL index names."""
    col = db.get_collection("tmdb_anilist_enrichment_cache")
    col.create_index("key", unique=True)
    col.create_index("purge_at", expireAfterSeconds=0)

import asyncio
import datetime
import re

import httpx
from quart import request

from app.api import anilist as anilist_api
from app.api import jikan as jikan_api
from app.lib.anilist_vocab import ANILIST_GENRES, ANILIST_GENRE_SET
from app.lib.id_resolver import resolve, resolve_mal_to_kitsu
from app.lib.log import get_logger
from app.routes.catalog.custom import _anilist_media_to_metas, _localize_meta_titles
from app.routes.catalog.formatting import filter_adult_catalog_metas, format_catalog_metas_async
from app.routes.catalog.sorting import apply_content_filters, resolve_title_lang
from app.routes.catalog.sorting.dubs import apply_catalog_dub_filter
from app.routes.utils import respond_with
from app.services.recommendations.shared_cache import AniListBudget

logger = get_logger("catalog")

_CACHE_COLLECTION = "show_page_catalog_cache"
_MEDIA_FIELDS = """
    id
    idMal
    type
    popularity
    episodes
    format
    description
    genres
    tags { name rank }
    isAdult
    status
    averageScore
    startDate { year month day }
    seasonYear
    nextAiringEpisode { episode airingAt }
    title {
      userPreferred
      english
      romaji
      native
    }
    coverImage {
      extraLarge
      large
      medium
    }
    bannerImage
"""

_GENRE_QUERY = f"""
query ($page: Int, $perPage: Int, $genres: [String]) {{
  Page(page: $page, perPage: $perPage) {{
    pageInfo {{ hasNextPage }}
    media(type: ANIME, genre_in: $genres, sort: POPULARITY_DESC) {{
      {_MEDIA_FIELDS}
    }}
  }}
}}
"""

_STUDIO_QUERY = f"""
query ($id: Int, $page: Int) {{
  Studio(id: $id) {{
    media(isMain: true, sort: POPULARITY_DESC, page: $page, perPage: 25) {{
      pageInfo {{ hasNextPage }}
      nodes {{
        {_MEDIA_FIELDS}
      }}
    }}
  }}
}}
"""

_PERSON_BOTH_QUERY = f"""
query ($id: Int, $page: Int) {{
  Staff(id: $id) {{
    characterMedia(sort: POPULARITY_DESC, page: $page, perPage: 25) {{
      pageInfo {{ hasNextPage }}
      nodes {{
        {_MEDIA_FIELDS}
      }}
    }}
    staffMedia(type: ANIME, sort: POPULARITY_DESC, page: $page, perPage: 25) {{
      pageInfo {{ hasNextPage }}
      nodes {{
        {_MEDIA_FIELDS}
      }}
    }}
  }}
}}
"""

_MAL_BATCH_QUERY = f"""
query ($ids: [Int]) {{
  Page(perPage: 50) {{
    media(id_in: $ids, type: ANIME) {{
      {_MEDIA_FIELDS}
    }}
  }}
}}
"""

_SIMILAR_QUERY = f"""
query ($id: Int) {{
  Media(id: $id, type: ANIME) {{
    recommendations(sort: RATING_DESC, perPage: 25) {{
      nodes {{
        mediaRecommendation {{
          {_MEDIA_FIELDS}
        }}
      }}
    }}
  }}
}}
"""

_AL_ID_RE = re.compile(r"^al[:-](\d{1,12})$")
_PERSON_ID_RE = re.compile(r"^(al|mal)[:-](\d{1,12})$")
_SIMILAR_ID_RE = re.compile(r"^(kitsu|mal|anilist):(\d{1,12})$")


def _now_naive_utc() -> datetime.datetime:
    return datetime.datetime.now(datetime.UTC).replace(tzinfo=None)


def _to_naive_utc(dt) -> datetime.datetime | None:
    if not isinstance(dt, datetime.datetime):
        return None
    if dt.tzinfo is not None:
        return dt.astimezone(datetime.UTC).replace(tzinfo=None)
    return dt


def _anime_only(nodes: list) -> list[dict]:
    return [
        node for node in (nodes or [])
        if isinstance(node, dict) and node.get("id") and node.get("type") == "ANIME"
    ]


def _is_quota_error(exc: Exception) -> bool:
    if isinstance(exc, anilist_api.AnilistRecommendationDeferred):
        return True
    if isinstance(exc, httpx.HTTPStatusError) and exc.response is not None and exc.response.status_code == 429:
        return True
    return False


async def _fetch_genre_raw(genre: str) -> tuple[list[dict], bool, bool]:
    if genre not in ANILIST_GENRE_SET:
        return [], False, False
    items: list[dict] = []
    seen: set[int] = set()
    budget_token = anilist_api.recommendation_attempt_budget.set(AniListBudget())
    try:
        for page in (1, 2):
            resp = await anilist_api._gql(None, _GENRE_QUERY, {"page": page, "perPage": 50, "genres": [genre]})
            page_obj = (resp.get("data") or {}).get("Page") if isinstance(resp, dict) else None
            if not isinstance(resp, dict) or resp.get("errors") or not isinstance(page_obj, dict):
                return [], False, True
            media_list = page_obj.get("media")
            if not isinstance(media_list, list):
                return [], False, True
            for node in _anime_only(media_list):
                mid = int(node["id"])
                if mid not in seen:
                    seen.add(mid)
                    items.append(node)
                    if len(items) >= 100:
                        return items, False, False
            if not (page_obj.get("pageInfo") or {}).get("hasNextPage") or not media_list:
                break
        return items, False, False
    except Exception as exc:
        if _is_quota_error(exc):
            return [], True, False
        logger.warning("Failed to fetch genre catalog %s: %s", genre, type(exc).__name__)
        return [], False, True
    finally:
        anilist_api.recommendation_attempt_budget.reset(budget_token)


async def _fetch_studio_raw(studio_id: int) -> tuple[list[dict], bool, bool]:
    items: list[dict] = []
    seen: set[int] = set()
    budget_token = anilist_api.recommendation_attempt_budget.set(AniListBudget())
    try:
        for page in range(1, 5):
            resp = await anilist_api._gql(None, _STUDIO_QUERY, {"id": studio_id, "page": page})
            if not isinstance(resp, dict) or resp.get("errors"):
                return [], False, True
            studio = (resp.get("data") or {}).get("Studio")
            if studio is None:
                return [], False, False
            conn = studio.get("media") if isinstance(studio, dict) else None
            if not isinstance(conn, dict) or not isinstance(conn.get("nodes"), list):
                return [], False, True
            nodes = conn["nodes"]
            for node in _anime_only(nodes):
                mid = int(node["id"])
                if mid not in seen:
                    seen.add(mid)
                    items.append(node)
                    if len(items) >= 100:
                        return items, False, False
            if not (conn.get("pageInfo") or {}).get("hasNextPage") or not nodes:
                break
        return items, False, False
    except Exception as exc:
        if _is_quota_error(exc):
            return [], True, False
        logger.warning("Failed to fetch studio catalog %s: %s", studio_id, type(exc).__name__)
        return [], False, True
    finally:
        anilist_api.recommendation_attempt_budget.reset(budget_token)


async def _fetch_anilist_person_raw(person_id: int) -> tuple[list[dict], bool, bool]:
    by_id: dict[int, dict] = {}
    budget_token = anilist_api.recommendation_attempt_budget.set(AniListBudget())
    try:
        char_has_next = True
        staff_has_next = True
        for page in (1, 2):
            if not (char_has_next or staff_has_next):
                break
            resp = await anilist_api._gql(None, _PERSON_BOTH_QUERY, {"id": person_id, "page": page})
            if not isinstance(resp, dict) or resp.get("errors"):
                return [], False, True
            staff = (resp.get("data") or {}).get("Staff")
            if staff is None:
                return [], False, False
            if not isinstance(staff, dict):
                return [], False, True

            for key, active in (("characterMedia", char_has_next), ("staffMedia", staff_has_next)):
                if not active:
                    continue
                conn = staff.get(key)
                if not isinstance(conn, dict) or not isinstance(conn.get("nodes"), list):
                    return [], False, True
                for node in _anime_only(conn["nodes"]):
                    by_id.setdefault(int(node["id"]), node)
                has_next = bool((conn.get("pageInfo") or {}).get("hasNextPage")) and bool(conn["nodes"])
                if key == "characterMedia":
                    char_has_next = has_next
                else:
                    staff_has_next = has_next

        merged = sorted(by_id.values(), key=lambda m: int(m.get("popularity") or 0), reverse=True)
        return merged, False, False
    except Exception as exc:
        if _is_quota_error(exc):
            return [], True, False
        logger.warning("Failed to fetch AniList person catalog %s: %s", person_id, type(exc).__name__)
        return [], False, True
    finally:
        anilist_api.recommendation_attempt_budget.reset(budget_token)


async def _fetch_mal_person_raw(person_id: int) -> tuple[list[dict], bool, bool]:
    from app.services.db import db

    if not jikan_api.get_jikan_endpoints():
        return [], False, True
    try:
        person = await jikan_api.get_person_full(person_id, raise_on_error=True)
    except Exception as exc:
        logger.warning("Failed to fetch Jikan person %s: %s", person_id, type(exc).__name__)
        return [], False, True

    if person is None:
        return [], False, False
    if not isinstance(person, dict):
        return [], False, True

    mal_ids: list[int] = []
    seen_mal: set[int] = set()
    for section in ("voices", "anime"):
        for entry in person.get(section) or []:
            if not isinstance(entry, dict):
                continue
            anime_obj = entry.get("anime") or {}
            raw_mid = anime_obj.get("mal_id") if isinstance(anime_obj, dict) else None
            if raw_mid is None:
                continue
            try:
                mid = int(raw_mid)
            except (TypeError, ValueError):
                continue
            if mid > 0 and mid not in seen_mal:
                seen_mal.add(mid)
                mal_ids.append(mid)
                if len(mal_ids) >= 100:
                    break
        if len(mal_ids) >= 100:
            break

    if not mal_ids:
        return [], False, False

    mal_queries = list({val for mid in mal_ids for val in (mid, str(mid))})
    mal_to_al: dict[int, int] = {}
    try:
        for doc in db.fribb_mappings.find({"mal_id": {"$in": mal_queries}}):
            if not isinstance(doc, dict):
                continue
            raw_m = doc.get("mal_id")
            raw_a = doc.get("anilist_id")
            if raw_m is None or raw_a is None:
                continue
            try:
                m_int = int(raw_m)
                a_int = int(raw_a)
            except (TypeError, ValueError):
                continue
            if m_int > 0 and a_int > 0 and m_int not in mal_to_al:
                mal_to_al[m_int] = a_int
    except Exception as exc:
        logger.warning("Failed to map MAL person credits via Fribb: %s", type(exc).__name__)
        return [], False, True

    ordered_al_ids: list[int] = []
    seen_al: set[int] = set()
    for mid in mal_ids:
        aid = mal_to_al.get(mid)
        if aid and aid not in seen_al:
            seen_al.add(aid)
            ordered_al_ids.append(aid)

    if not ordered_al_ids:
        return [], False, False

    media_by_id: dict[int, dict] = {}
    budget_token = anilist_api.recommendation_attempt_budget.set(AniListBudget())
    try:
        for start in range(0, len(ordered_al_ids), 50):
            batch = ordered_al_ids[start : start + 50]
            resp = await anilist_api._gql(None, _MAL_BATCH_QUERY, {"ids": batch})
            page_obj = (resp.get("data") or {}).get("Page") if isinstance(resp, dict) else None
            if not isinstance(resp, dict) or resp.get("errors") or not isinstance(page_obj, dict) or not isinstance(page_obj.get("media"), list):
                return [], False, True
            for node in _anime_only(page_obj["media"]):
                media_by_id[int(node["id"])] = node
        return [media_by_id[aid] for aid in ordered_al_ids if aid in media_by_id], False, False
    except Exception as exc:
        if _is_quota_error(exc):
            return [], True, False
        logger.warning("Failed to load AniList batches for MAL person %s: %s", person_id, type(exc).__name__)
        return [], False, True
    finally:
        anilist_api.recommendation_attempt_budget.reset(budget_token)


async def _resolve_to_anilist_id(prefix: str, raw_id: str) -> int | None:
    if prefix == "anilist":
        return int(raw_id)
    if prefix == "kitsu":
        _, al_id = await resolve(raw_id)
        return int(al_id) if al_id and str(al_id).isdigit() else None
    if prefix == "mal":
        from app.services.db import db

        for col_name in ("fribb_mappings", "id_cache"):
            doc = db.get_collection(col_name).find_one({"mal_id": {"$in": [raw_id, int(raw_id)]}})
            if isinstance(doc, dict) and doc.get("anilist_id") and str(doc["anilist_id"]).isdigit():
                return int(doc["anilist_id"])
        kitsu_id = await resolve_mal_to_kitsu(raw_id)
        if kitsu_id:
            _, al_id = await resolve(kitsu_id)
            return int(al_id) if al_id and str(al_id).isdigit() else None
    return None


async def _fetch_similar_raw(prefix: str, raw_id: str) -> tuple[list[dict], bool, bool]:
    al_id = await _resolve_to_anilist_id(prefix, raw_id)
    if not al_id:
        return [], False, False

    budget_token = anilist_api.recommendation_attempt_budget.set(AniListBudget())
    try:
        resp = await anilist_api._gql(None, _SIMILAR_QUERY, {"id": al_id})
        if not isinstance(resp, dict) or resp.get("errors"):
            return [], False, True
        media = (resp.get("data") or {}).get("Media")
        if media is None:
            return [], False, False
        recs = (media.get("recommendations") or {}).get("nodes") if isinstance(media, dict) else None
        if not isinstance(recs, list):
            return [], False, True
        items: list[dict] = []
        seen: set[int] = set()
        for entry in recs:
            if not isinstance(entry, dict):
                continue
            rec = entry.get("mediaRecommendation")
            if not isinstance(rec, dict) or not rec.get("id") or rec.get("type") != "ANIME":
                continue
            rid = int(rec["id"])
            if rid not in seen:
                seen.add(rid)
                items.append(rec)
        return items, False, False
    except Exception as exc:
        if _is_quota_error(exc):
            return [], True, False
        logger.warning("Failed to fetch similar catalog for %s:%s: %s", prefix, raw_id, type(exc).__name__)
        return [], False, True
    finally:
        anilist_api.recommendation_attempt_budget.reset(budget_token)


def _read_raw_cache(cache_key: str) -> list[dict] | None:
    from app.services.db import db

    col = db.get_collection(_CACHE_COLLECTION)
    now = _now_naive_utc()
    try:
        doc = col.find_one({"key": cache_key})
        exp = _to_naive_utc(doc.get("expires_at")) if doc else None
        if doc and exp and exp > now and isinstance(doc.get("items"), list):
            return doc["items"]
    except Exception as exc:
        logger.warning("Failed to read show_page_catalog_cache for %s: %s", cache_key, type(exc).__name__)
    return None


def _raw_cache_fresh(cache_key: str, min_remaining: datetime.timedelta = datetime.timedelta(hours=2)) -> bool:
    from app.services.db import db

    col = db.get_collection(_CACHE_COLLECTION)
    now = _now_naive_utc()
    try:
        doc = col.find_one({"key": cache_key}, {"expires_at": 1, "items": 1})
        exp = _to_naive_utc(doc.get("expires_at")) if doc else None
        return bool(doc and exp and exp > now + min_remaining and isinstance(doc.get("items"), list))
    except Exception as exc:
        logger.warning("Failed to check show_page_catalog_cache freshness for %s: %s", cache_key, type(exc).__name__)
        return False


def _write_raw_cache(cache_key: str, items: list[dict]) -> None:
    from app.services.db import db

    col = db.get_collection(_CACHE_COLLECTION)
    now = _now_naive_utc()
    try:
        col.update_one(
            {"key": cache_key},
            {
                "$set": {
                    "key": cache_key,
                    "items": items,
                    "expires_at": now + datetime.timedelta(hours=24),
                    "updated_at": now,
                }
            },
            upsert=True,
        )
    except Exception as exc:
        logger.warning("Failed to write show_page_catalog_cache for %s: %s", cache_key, type(exc).__name__)


_REQUEST_WAIT_SECONDS = 2.8
_PERSON_STUDIO_WAIT_SECONDS = 5.0
_WARM_LEASE_KEY = "warm_genre_catalogs"
_WARM_LEASE_SECONDS = 300
_WARM_INTERVAL_SECONDS = 12 * 3600
_inflight_fetches: dict[str, asyncio.Task] = {}


def _wait_timeout(catalog_id: str) -> float:
    if catalog_id in ("anisync_person", "anisync_studio") and _REQUEST_WAIT_SECONDS >= 2.8:
        return _PERSON_STUDIO_WAIT_SECONDS
    return _REQUEST_WAIT_SECONDS


async def warm_genre_catalogs_once(pause: float = 2.0) -> int:
    from app.services.db.write_leases import claim_write_lease, release_write_lease, renew_write_lease

    owner = await asyncio.to_thread(claim_write_lease, _WARM_LEASE_KEY, _WARM_LEASE_SECONDS)
    if not owner:
        return 0
    warmed = 0
    try:
        for genre in ANILIST_GENRES:
            cache_key = f"genre:{genre}"
            # Refresh anything that would expire before the next round, so a genre never sits cold between rounds.
            if await asyncio.to_thread(
                _raw_cache_fresh, cache_key, datetime.timedelta(seconds=_WARM_INTERVAL_SECONDS + 7200)
            ):
                continue
            if not await asyncio.to_thread(renew_write_lease, _WARM_LEASE_KEY, owner, _WARM_LEASE_SECONDS):
                break
            items, deferred, failed = await _fetch_genre_raw(genre)
            if deferred:
                logger.info("Genre warm stopped at %s after AniList quota limit", genre)
                break
            if not failed:
                await asyncio.to_thread(_write_raw_cache, cache_key, items)
                warmed += 1
            if pause > 0:
                await asyncio.sleep(pause)
    finally:
        await asyncio.to_thread(release_write_lease, _WARM_LEASE_KEY, owner)
    return warmed


async def warm_genre_catalogs_loop() -> None:
    await asyncio.sleep(10)
    while True:
        try:
            warmed = await warm_genre_catalogs_once()
            if warmed:
                logger.info("Warmed %d genre catalogs", warmed)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.warning("Genre catalog warm failed: %s", type(exc).__name__)
        await asyncio.sleep(_WARM_INTERVAL_SECONDS)


def _get_or_start_fetch_task(cache_key: str, coro_factory) -> asyncio.Task:
    loop = asyncio.get_running_loop()
    existing = _inflight_fetches.get(cache_key)
    if existing is not None and not existing.done() and existing.get_loop() is loop:
        return existing
    task = asyncio.create_task(coro_factory())
    _inflight_fetches[cache_key] = task

    def _cleanup(done_task: asyncio.Task) -> None:
        if _inflight_fetches.get(cache_key) is done_task:
            _inflight_fetches.pop(cache_key, None)
        if not done_task.cancelled():
            done_task.exception()

    task.add_done_callback(_cleanup)
    return task


async def handle_show_page_catalog(user: dict, user_id: str, catalog_type: str, catalog_id: str, filters: dict, extras: str = ""):
    if catalog_id == "anisync_genre":
        if catalog_type != "anime":
            return await respond_with({"metas": []})
        raw_val = (filters.get("genre") or request.args.get("genre") or "").strip()
        if raw_val not in ANILIST_GENRE_SET:
            return await respond_with({"metas": []})
        cache_key = f"genre:{raw_val}"
        cache_max_age = 21600
        fetcher_fn, fetcher_arg = _fetch_genre_raw, (raw_val,)
    elif catalog_id == "anisync_studio":
        if catalog_type != "anime":
            return await respond_with({"metas": []})
        raw_val = (
            filters.get("genre")
            or request.args.get("genre")
            or filters.get("studio")
            or request.args.get("studio")
            or ""
        ).strip()
        m = _AL_ID_RE.match(raw_val)
        if not m:
            return await respond_with({"metas": []})
        studio_id = int(m.group(1))
        cache_key = f"studio:al:{studio_id}"
        cache_max_age = 21600
        fetcher_fn, fetcher_arg = _fetch_studio_raw, (studio_id,)
    elif catalog_id == "anisync_person":
        if catalog_type != "anime":
            return await respond_with({"metas": []})
        raw_val = (
            filters.get("genre")
            or request.args.get("genre")
            or filters.get("person")
            or request.args.get("person")
            or ""
        ).strip()
        m = _PERSON_ID_RE.match(raw_val)
        if not m:
            return await respond_with({"metas": []})
        src, pid = m.group(1), int(m.group(2))
        cache_key = f"person:{src}:{pid}"
        cache_max_age = 21600
        fetcher_fn = _fetch_anilist_person_raw if src == "al" else _fetch_mal_person_raw
        fetcher_arg = (pid,)
    elif catalog_id == "anisync_similar":
        if catalog_type not in ("series", "movie"):
            return await respond_with({"metas": []})
        raw_val = (filters.get("similar") or request.args.get("similar") or "").strip()
        m = _SIMILAR_ID_RE.match(raw_val)
        if not m:
            return await respond_with({"metas": []})
        prefix, raw_id = m.group(1), m.group(2)
        cache_key = f"similar:{raw_val}"
        cache_max_age = 86400
        fetcher_fn, fetcher_arg = _fetch_similar_raw, (prefix, raw_id)
    else:
        return await respond_with({"metas": []})

    try:
        skip = max(0, int(filters.get("skip", 0)))
    except (TypeError, ValueError):
        skip = 0

    raw_items = _read_raw_cache(cache_key)
    if raw_items is None:
        async def _fetch_and_cache() -> tuple[list[dict], bool, bool]:
            items, deferred, failed = await fetcher_fn(*fetcher_arg)
            if not deferred and not failed:
                _write_raw_cache(cache_key, items)
            return items, deferred, failed

        task = _get_or_start_fetch_task(cache_key, _fetch_and_cache)
        try:
            raw_items, deferred, failed = await asyncio.wait_for(asyncio.shield(task), timeout=_wait_timeout(catalog_id))
        except TimeoutError:
            return await respond_with({"metas": []}, max_age=30)
        if deferred or failed:
            return await respond_with({"metas": []}, max_age=30)

    hide_nsfw = user.get("hide_nsfw", True)
    candidates = [
        item for item in raw_items
        if isinstance(item, dict) and (not hide_nsfw or type(item.get("isAdult")) is bool)
    ]
    metas = await _anilist_media_to_metas(candidates)
    metas = [m for m in metas if m.get("kitsu_id")]

    title_lang = resolve_title_lang(user)
    metas = _localize_meta_titles(metas, title_lang)
    if hide_nsfw:
        metas = filter_adult_catalog_metas(metas)
    metas = await apply_catalog_dub_filter(metas, user, catalog_id)
    pending = {}
    metas = await apply_content_filters(metas, user, catalog_id, context="catalog", pending=pending)
    if pending:
        # Release dates are still being fetched: a hidden movie may show for now, so don't cache for a day.
        cache_max_age = 300

    deduped = []
    seen_ids = set()
    for m in metas:
        mid = m.get("id")
        if mid and mid not in seen_ids:
            seen_ids.add(mid)
            deduped.append(m)

    paged = deduped[:25] if catalog_id == "anisync_similar" else deduped[skip : skip + 50]
    formatted = await format_catalog_metas_async(paged, user, catalog_type, catalog_id)
    return await respond_with({"metas": formatted}, max_age=cache_max_age, stale_while_revalidate=600)

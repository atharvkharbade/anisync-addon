import asyncio
import datetime

from app.lib.anilist_covers import best_cover, hd_cover_url
from app.api import anilist as anilist_api
from app.api import mal as mal_api
from app.api import simkl as simkl_api
from app.lib.id_resolver import kitsu_id_from_kitsu_mappings
from app.lib.log import get_logger
from app.services.db.watchlist import drop_outdated_duplicates

logger = get_logger("catalog")

# Few accounts have duplicate entries, so a clean list is rarely checked again.
_DUPLICATES_CLEAN_FOR = datetime.timedelta(hours=24)
_DUPLICATES_FOUND_FOR = datetime.timedelta(minutes=15)
_DUPLICATES_GRACE = datetime.timedelta(hours=1)
_DUPLICATES_TIMEOUT_SECONDS = 6
_DUPLICATES_POLL_SECONDS = 0.2


async def get_cached_mal_user_anime_list(user_id: str, token: str, status: str) -> list:
    from app.services.db import db

    now = datetime.datetime.utcnow()
    cache_col = db.get_collection("user_watchlist_cache")
    try:
        cached = cache_col.find_one({"uid": user_id, "tracker": "mal", "status": status})
        if cached and cached.get("fetched_at") and (now - cached.get("fetched_at")) < datetime.timedelta(minutes=15):
            return cached["data"]
    except Exception as e:
        logger.error("Failed to query user_watchlist_cache (MAL): %s", type(e).__name__)
        cached = None

    try:
        # Follow MAL's paging (up to 5000 titles) so long lists are complete before filtering and paging.
        data_items = []
        for _ in range(5):
            res = await mal_api.get_user_anime_list(token, status=status, limit=1000, offset=len(data_items))
            page = res.get("data") or []
            data_items.extend(page)
            if not page or not (res.get("paging") or {}).get("next"):
                break
        from app.services.db import reset_mal_error_counter

        reset_mal_error_counter(user_id, expected_token=token)
        try:
            cache_col.update_one(
                {"uid": user_id, "tracker": "mal", "status": status},
                {
                    "$set": {
                        "uid": user_id,
                        "tracker": "mal",
                        "status": status,
                        "data": data_items,
                        "fetched_at": now,
                        "expires_at": now + datetime.timedelta(days=7),
                    }
                },
                upsert=True,
            )
        except Exception as e:
            logger.error("Failed to write user_watchlist_cache (MAL): %s", type(e).__name__)
        return data_items
    except Exception as e:
        from app.api.mal import MalTokenInvalidError

        if isinstance(e, MalTokenInvalidError):
            logger.warning("MAL token invalid during get_cached_mal_user_anime_list: %s", type(e).__name__)
            from app.services.db import handle_invalid_mal_token

            handle_invalid_mal_token(user_id, expected_token=token)
        if cached:
            logger.warning("MAL API failed, returning expired cache: %s", type(e).__name__)
            return cached["data"]
        raise e


def _claim_duplicate_check(cache_col, cache_id: str, user_id: str) -> bool:
    """Let one request check at a time. The claim also spaces out retries when AniList fails."""
    from pymongo.errors import DuplicateKeyError

    now = datetime.datetime.utcnow()
    try:
        cache_col.update_one(
            {"_id": cache_id, "check_after": {"$lte": now}},
            {
                "$set": {
                    "check_after": now + _DUPLICATES_FOUND_FOR,
                    "checking_until": now + datetime.timedelta(seconds=_DUPLICATES_TIMEOUT_SECONDS + 1),
                },
                "$setOnInsert": {
                    "uid": user_id,
                    "tracker": "anilist",
                    "status": "DUPLICATES",
                    "data": [],
                    "expires_at": now + _DUPLICATES_FOUND_FOR + _DUPLICATES_GRACE,
                },
            },
            upsert=True,
        )
        return True
    except DuplicateKeyError:
        return False


async def _check_duplicates(cache_col, cache_id: str, token: str, anilist_uid: int) -> list[dict]:
    result = {}
    try:
        async with asyncio.timeout(_DUPLICATES_TIMEOUT_SECONDS):
            found = await anilist_api.get_outdated_duplicate_entries(token, user_id=anilist_uid)
        check_after = datetime.datetime.utcnow() + (_DUPLICATES_FOUND_FOR if found else _DUPLICATES_CLEAN_FOR)
        result = {
            "data": found,
            "checked": True,
            "check_after": check_after,
            # When checks keep failing, the old answer is dropped rather than hiding a show for days.
            "expires_at": check_after + _DUPLICATES_GRACE,
        }
        return found
    except asyncio.CancelledError:
        # AniList didn't fail, so the next row may try again at once.
        result = {"check_after": datetime.datetime.utcnow()}
        raise
    except Exception as e:
        logger.warning("Could not check AniList for duplicate entries: %s", type(e).__name__)
        return []
    finally:
        try:
            cache_col.update_one(
                {"_id": cache_id}, {"$set": {**result, "checking_until": datetime.datetime.utcnow()}},
            )
        except Exception as e:
            logger.warning("Could not save the duplicate entry check: %s", type(e).__name__)


async def _get_outdated_duplicates(user_id: str, token: str, anilist_uid: int) -> list[dict]:
    """Entries AniList holds a newer copy of. Never raises: the lists still load without it.

    Only the first check holds the rows up; later ones run in the background while the last answer is used.
    """
    from app.lib.meta_providers import _schedule_bg
    from app.services.db import db

    try:
        cache_col = db.get_collection("user_watchlist_cache")
        cache_id = f"anilist-duplicates:{user_id}:{anilist_uid}"
        saved = cache_col.find_one({"_id": cache_id})
        due = not saved or saved["check_after"] <= datetime.datetime.utcnow()
        claimed = due and _claim_duplicate_check(cache_col, cache_id, user_id)
        if saved and saved.get("checked"):
            if claimed:
                _schedule_bg(lambda: _check_duplicates(cache_col, cache_id, token, anilist_uid))
            return saved["data"]
        if claimed:
            return await _check_duplicates(cache_col, cache_id, token, anilist_uid)
        # Rows load together, so another one may be running the first check right now.
        saved = cache_col.find_one({"_id": cache_id})
        while saved and saved["checking_until"] > datetime.datetime.utcnow():
            await asyncio.sleep(_DUPLICATES_POLL_SECONDS)
            saved = cache_col.find_one({"_id": cache_id})
        return saved["data"] if saved else []
    except Exception as e:
        logger.warning("Could not read the duplicate entry check: %s", type(e).__name__)
        return []


async def get_cached_anilist_user_anime_list(user_id: str, token: str, anilist_uid: int, status: str) -> dict:
    """One status list, without entries AniList holds a newer copy of."""
    outdated = asyncio.create_task(_get_outdated_duplicates(user_id, token, anilist_uid))
    try:
        collection = await _get_cached_anilist_list(user_id, token, anilist_uid, status)
        return drop_outdated_duplicates(collection, await outdated)
    finally:
        outdated.cancel()


async def _get_cached_anilist_list(user_id: str, token: str, anilist_uid: int, status: str) -> dict:
    from app.services.db import db, reset_anilist_error_counter

    now = datetime.datetime.utcnow()
    cache_col = db.get_collection("user_watchlist_cache")
    try:
        cached = cache_col.find_one({"uid": user_id, "tracker": "anilist", "status": status})
        if cached and cached.get("fetched_at") and (now - cached.get("fetched_at")) < datetime.timedelta(minutes=15):
            return cached["data"]
    except Exception as e:
        logger.error("Failed to query user_watchlist_cache (AniList): %s", type(e).__name__)
        cached = None

    try:
        collection = await anilist_api.get_user_anime_list(token, user_id=anilist_uid, status=status)
        reset_anilist_error_counter(user_id, expected_token=token)
        try:
            cache_col.update_one(
                {"uid": user_id, "tracker": "anilist", "status": status},
                {
                    "$set": {
                        "uid": user_id,
                        "tracker": "anilist",
                        "status": status,
                        "data": collection,
                        "fetched_at": now,
                        "expires_at": now + datetime.timedelta(days=7),
                    }
                },
                upsert=True,
            )
        except Exception as e:
            logger.error("Failed to write user_watchlist_cache (AniList): %s", type(e).__name__)
        return collection
    except anilist_api.AnilistTokenInvalidError as e:
        from app.services.db import handle_invalid_anilist_token

        handle_invalid_anilist_token(user_id, expected_token=token)
        raise e
    except Exception as e:
        if cached:
            logger.warning("AniList API failed, returning expired cache: %s", type(e).__name__)
            return cached["data"]
        raise e


async def get_cached_anilist_favourites(user_id: str, token: str, anilist_uid: int) -> list:
    from app.services.db import db, reset_anilist_error_counter

    now = datetime.datetime.utcnow()
    cache_col = db.get_collection("user_watchlist_cache")
    cache_key = {"uid": user_id, "tracker": "anilist", "status": "FAVOURITES", "anilist_id": anilist_uid}
    try:
        cached = cache_col.find_one(cache_key)
        if cached and cached.get("fetched_at") and (now - cached.get("fetched_at")) < datetime.timedelta(minutes=15):
            return cached["data"]
    except Exception as e:
        logger.error("Failed to query user_watchlist_cache (AniList favourites): %s", type(e).__name__)
        cached = None

    try:
        nodes = await anilist_api.get_user_favourites(token, user_id=anilist_uid, max_items=500)
        reset_anilist_error_counter(user_id, expected_token=token)
        try:
            cache_col.update_one(
                cache_key,
                {
                    "$set": {
                        **cache_key,
                        "data": nodes,
                        "fetched_at": now,
                        "expires_at": now + datetime.timedelta(days=7),
                    }
                },
                upsert=True,
            )
        except Exception as e:
            logger.error("Failed to write user_watchlist_cache (AniList favourites): %s", type(e).__name__)
        return nodes
    except anilist_api.AnilistTokenInvalidError as e:
        from app.services.db import handle_invalid_anilist_token

        handle_invalid_anilist_token(user_id, expected_token=token)
        raise e
    except Exception as e:
        if cached:
            logger.warning("AniList favourites API failed, returning expired cache: %s", type(e).__name__)
            return cached["data"]
        raise e


async def get_cached_anilist_custom_lists(user_id: str, token: str, anilist_uid: int) -> list[dict]:
    from app.services.db import db, reset_anilist_error_counter, users_collection

    now = datetime.datetime.utcnow()
    cache_col = db.get_collection("user_watchlist_cache")
    cache_key = {"uid": user_id, "tracker": "anilist", "status": "CUSTOM_LISTS", "anilist_id": anilist_uid}
    try:
        cached = cache_col.find_one(cache_key)
        if cached and cached.get("fetched_at") and (now - cached.get("fetched_at")) < datetime.timedelta(minutes=10):
            return cached["data"]
    except Exception as e:
        logger.error("Failed to query user_watchlist_cache (AniList custom lists): %s", type(e).__name__)
        cached = None

    try:
        custom_lists = await anilist_api.get_user_custom_anime_lists(token, user_id=anilist_uid)
        reset_anilist_error_counter(user_id, expected_token=token)
        try:
            names = _anilist_custom_list_names(custom_lists)
            changed = users_collection.update_one(
                {
                    "uid": user_id, "anilist_token": token, "anilist_id": {"$in": [None, anilist_uid, str(anilist_uid)]},
                    "$or": [
                        {"anilist_custom_lists_user_id": {"$ne": str(anilist_uid)}},
                        {"anilist_custom_lists": {"$ne": names}},
                    ],
                },
                {"$set": {"anilist_custom_lists": names, "anilist_custom_lists_user_id": str(anilist_uid)}},
            )
            cache_col.update_one(
                cache_key,
                {
                    "$set": {
                        **cache_key,
                        "data": custom_lists,
                        "fetched_at": now,
                        "expires_at": now + datetime.timedelta(days=7),
                    }
                },
                upsert=True,
            )
            if changed.modified_count:
                from app.services.stremio_catalog_push import request_push

                request_push(user_id)
        except Exception as e:
            logger.error("Failed to write user_watchlist_cache (AniList custom lists): %s", type(e).__name__)
        return custom_lists
    except anilist_api.AnilistTokenInvalidError as e:
        from app.services.db import handle_invalid_anilist_token

        handle_invalid_anilist_token(user_id, expected_token=token)
        raise e
    except Exception as e:
        if cached:
            logger.warning("AniList custom lists API failed, returning expired cache: %s", type(e).__name__)
            return cached["data"]
        raise e


async def get_cached_anilist_custom_list_names(user_id: str, token: str, anilist_uid: int) -> list[dict]:
    custom_lists = await get_cached_anilist_custom_lists(user_id, token, anilist_uid)
    return _anilist_custom_list_names(custom_lists)


def _anilist_custom_list_names(custom_lists: list[dict]) -> list[dict]:
    result = []
    seen = set()
    for lst in custom_lists:
        name = str(lst.get("name") or "")
        if not name:
            continue
        key = anilist_api.anilist_custom_list_key(name)
        if key in seen:
            continue
        seen.add(key)
        result.append({"key": key, "name": name})
    return result


async def get_cached_simkl_user_anime_list(user_id: str, token: str, status: str) -> list:
    from app.services.db import db

    status = simkl_api.normalize_simkl_status(status) if status else status
    now = datetime.datetime.utcnow()
    cache_col = db.get_collection("user_watchlist_cache")
    try:
        cached = cache_col.find_one({"uid": user_id, "tracker": "simkl", "status": status})
        if cached and cached.get("fetched_at") and (now - cached.get("fetched_at")) < datetime.timedelta(minutes=15):
            return simkl_api.normalize_anime_list(cached["data"])
    except Exception as e:
        logger.error("Failed to query user_watchlist_cache (Simkl): %s", type(e).__name__)
        cached = None

    try:
        from app.services.db.tokens import simkl_limits

        paused_until, budget_low = simkl_limits(user_id)
        if paused_until is not None or budget_low:
            if cached:
                return simkl_api.normalize_anime_list(cached["data"])
        # The shared library is kept current with Simkl's activities + date_from deltas.
        from app.services.simkl_library import CATALOG_FRESH_FOR, get_simkl_library, items_with_status

        collection = items_with_status(
            await get_simkl_library(user_id, token, max_age=CATALOG_FRESH_FOR, respect_budget=True),
            status,
        )
        try:
            cache_col.update_one(
                {"uid": user_id, "tracker": "simkl", "status": status},
                {
                    "$set": {
                        "uid": user_id,
                        "tracker": "simkl",
                        "status": status,
                        "data": collection,
                        "fetched_at": now,
                        "expires_at": now + datetime.timedelta(days=7),
                    }
                },
                upsert=True,
            )
        except Exception as e:
            logger.error("Failed to write user_watchlist_cache (Simkl): %s", type(e).__name__)
        return collection
    except Exception as e:
        from app.api.simkl import SimklTokenInvalidError

        if isinstance(e, SimklTokenInvalidError):
            logger.warning("Simkl token invalid during get_cached_simkl_user_anime_list: %s", type(e).__name__)
        if cached:
            logger.warning("Simkl API failed, returning expired cache: %s", type(e).__name__)
            return simkl_api.normalize_anime_list(cached["data"])
        raise e


async def fetch_anilist_details_in_bulk(
    mal_ids: list[str] | None = None, anilist_ids: list[str] | None = None, *, namespaced: bool = False
) -> dict:
    mal_ids = [str(m) for m in (mal_ids or []) if m]
    direct_al_ids = [str(a) for a in (anilist_ids or []) if a]
    if not mal_ids and not direct_al_ids:
        return {}
    from app.services.db import db, id_cache_collection

    mal_to_anilist = {}
    if mal_ids:
        try:
            cache_docs = list(id_cache_collection.find({"mal_id": {"$in": mal_ids}}))
            mal_to_anilist = {str(doc["mal_id"]): str(doc["anilist_id"]) for doc in cache_docs if doc.get("anilist_id")}
        except Exception as e:
            logger.error("Failed to fetch id_cache in bulk: %s", type(e).__name__)
            mal_to_anilist = {}

        # Resolve any uncached MAL IDs via local MongoDB fribb_mappings database (zero external network latency)
        uncached_mal_ids = [mid for mid in mal_ids if mid not in mal_to_anilist]
        if uncached_mal_ids:
            try:
                fribb_docs = list(db.fribb_mappings.find({"mal_id": {"$in": uncached_mal_ids}}))
                for fdoc in fribb_docs:
                    m_id = str(fdoc.get("mal_id") or "")
                    al_id = str(fdoc.get("anilist_id") or "")
                    if m_id and al_id:
                        mal_to_anilist[m_id] = al_id
            except Exception as e:
                logger.error("Failed to query fribb_mappings for bulk AniList details: %s", type(e).__name__)

            # 3. HTTP Fallback for any remaining unmapped IDs (e.g. brand new / niche anime not yet in Fribb)
            remaining_mal_ids = [mid for mid in uncached_mal_ids if mid not in mal_to_anilist]
            if remaining_mal_ids:
                from app.lib.id_resolver import resolve_mal_to_kitsu

                sem = asyncio.Semaphore(10)

                async def resolve_with_sem(mid):
                    async with sem:
                        try:
                            await resolve_mal_to_kitsu(mid)
                        except Exception as ex:
                            logger.warning("Tier 3 fallback failed for MAL ID %s: %s", mid, type(ex).__name__)

                await asyncio.gather(*[resolve_with_sem(mid) for mid in remaining_mal_ids])

                # Check id_cache for newly resolved items
                try:
                    fresh_docs = list(id_cache_collection.find({"mal_id": {"$in": remaining_mal_ids}}))
                    for doc in fresh_docs:
                        if doc.get("mal_id") and doc.get("anilist_id"):
                            mal_to_anilist[str(doc["mal_id"])] = str(doc["anilist_id"])
                except Exception as e:
                    logger.error("Failed to re-query id_cache after Tier 3 resolution: %s", type(e).__name__)

    target_al_ids = set(direct_al_ids)
    target_al_ids.update(mal_to_anilist.values())
    target_al_ids = [x for x in target_al_ids if x]
    if not target_al_ids:
        return {}

    # 1. Query local airing cache
    now = datetime.datetime.utcnow()
    airing_col = db.get_collection("anilist_airing_cache")
    cached_details = {}
    try:
        cached_docs = list(
            airing_col.find({"anilist_id": {"$in": [int(x) for x in target_al_ids if x.isdigit()]}, "expires_at": {"$gt": now}})
        )
        for doc in cached_docs:
            cached_details[str(doc["anilist_id"])] = {
                "id": doc["anilist_id"],
                "status": doc.get("status"),
                "format": doc.get("format"),
                "nextAiringEpisode": doc.get("nextAiringEpisode"),
                "averageScore": doc.get("averageScore"),
                "episodes": doc.get("episodes"),
                "startDate": doc.get("startDate"),
                "endDate": doc.get("endDate"),
                "title": doc.get("title"),
                "coverImage": hd_cover_url(doc.get("coverImage")),
                "bannerImage": doc.get("bannerImage") or "",
            }
    except Exception as e:
        logger.error("Failed to read from anilist_airing_cache: %s", type(e).__name__)

    # 2. Determine which IDs need to be fetched
    uncached_anilist_ids = [aid for aid in target_al_ids if aid not in cached_details]

    if uncached_anilist_ids:
        query = """
        query ($ids: [Int]) {
          Page(page: 1, perPage: 50) {
            media(id_in: $ids, type: ANIME) {
              id
              status
              format
              averageScore
              episodes
              startDate {
                year
                month
                day
              }
              endDate {
                year
                month
                day
              }
              nextAiringEpisode {
                episode
                airingAt
              }
              title {
                english
                romaji
                native
                userPreferred
              }
              coverImage {
                extraLarge
                large
              }
              bannerImage
            }
          }
        }
        """
        try:
            chunks = [uncached_anilist_ids[i : i + 50] for i in range(0, len(uncached_anilist_ids), 50)]

            async def fetch_chunk(chunk_ids):
                try:
                    res = await anilist_api._gql(None, query, {"ids": [int(x) for x in chunk_ids if x.isdigit()]})
                    return res.get("data", {}).get("Page", {}).get("media", [])
                except Exception as e:
                    logger.error("AniList chunk query failed: %s", type(e).__name__)
                return []

            tasks = [fetch_chunk(c) for c in chunks]
            results = await asyncio.gather(*tasks)

            media_list = []
            for r in results:
                media_list.extend(r)

            for media in media_list:
                aid = media.get("id")
                if not aid:
                    continue
                status = media.get("status", "")
                m_format = media.get("format")
                next_ep = media.get("nextAiringEpisode")
                avg_score = media.get("averageScore")
                m_title = media.get("title")
                cover_img = best_cover(media.get("coverImage"))
                banner_img = media.get("bannerImage") or ""
                media["coverImage"] = cover_img
                media["bannerImage"] = banner_img

                # Expiry calculations:
                if status == "FINISHED":
                    expires_at = now + datetime.timedelta(days=30)
                elif next_ep and next_ep.get("airingAt"):
                    target_time = datetime.datetime.fromtimestamp(next_ep["airingAt"]) + datetime.timedelta(minutes=15)
                    max_cap = now + datetime.timedelta(hours=12)
                    expires_at = min(target_time, max_cap)
                elif status == "NOT_YET_RELEASED":
                    expires_at = now + datetime.timedelta(days=2)
                else:
                    expires_at = now + datetime.timedelta(hours=12)

                try:
                    airing_col.update_one(
                        {"anilist_id": int(aid)},
                        {
                            "$set": {
                                "anilist_id": int(aid),
                                "status": status,
                                "format": m_format,
                                "nextAiringEpisode": next_ep,
                                "averageScore": avg_score,
                                "episodes": media.get("episodes"),
                                "startDate": media.get("startDate"),
                                "endDate": media.get("endDate"),
                                "title": m_title,
                                "coverImage": cover_img,
                                "bannerImage": banner_img,
                                "expires_at": expires_at,
                            }
                        },
                        upsert=True,
                    )
                except Exception as e:
                    logger.error("Failed to update anilist_airing_cache: %s", type(e).__name__)

                cached_details[str(aid)] = media
        except Exception as e:
            logger.error("Failed bulk AniList query: %s", type(e).__name__)

    # 3. Map back to MAL IDs and AniList IDs
    result_details = {}
    for mid, aid in mal_to_anilist.items():
        if aid in cached_details:
            result_details[str(mid)] = cached_details[aid]
            if namespaced:
                result_details[f"mal:{mid}"] = cached_details[aid]
    for aid in target_al_ids:
        if aid in cached_details:
            result_details[str(aid)] = cached_details[aid]
            if namespaced:
                result_details[f"anilist:{aid}"] = cached_details[aid]
    return result_details


_watchlist_kitsu_bg_tasks: set[asyncio.Task] = set()


def schedule_watchlist_kitsu_resolution(unresolved_items: list[tuple]):
    """
    Schedules background resolution of up to 10 unmapped items: (site, ext_id, fallback_ext_id)
    via kitsu_id_from_kitsu_mappings so their Kitsu IDs land in id_cache for next time.
    Does not block the page response.
    Retains the background task in _watchlist_kitsu_bg_tasks to prevent garbage collection.
    """
    if not unresolved_items:
        return
    items_to_resolve = unresolved_items[:10]

    async def _runner():
        for item in items_to_resolve:
            # (site, ext_id, fallback_id) or (site, ext_id, fallback_id, simkl_id)
            site, ext_id, fallback_id = item[0], item[1], item[2]
            simkl_id = item[3] if len(item) > 3 else None
            try:
                kid = await kitsu_id_from_kitsu_mappings(
                    site, ext_id, mal_id=fallback_id if site == "anilist" else None
                )
                if not kid and fallback_id:
                    fallback_site = "mal" if site == "anilist" else "anilist"
                    kid = await kitsu_id_from_kitsu_mappings(
                        fallback_site, fallback_id, anilist_id=ext_id if site == "anilist" else None
                    )
                if kid and simkl_id:
                    # Simkl watchlists look shows up by simkl_id; without this the lookup would repeat every load
                    from app.services.db import attach_simkl_id

                    attach_simkl_id(kid, simkl_id)
            except Exception as e:
                logger.debug("Background kitsu resolution failed for %s:%s: %s", site, ext_id, type(e).__name__)

    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        return

    task = loop.create_task(_runner())
    _watchlist_kitsu_bg_tasks.add(task)
    task.add_done_callback(_watchlist_kitsu_bg_tasks.discard)

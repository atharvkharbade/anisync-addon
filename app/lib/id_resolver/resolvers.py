import asyncio
from contextvars import ContextVar
from datetime import UTC, datetime, timedelta

from app.lib.log import get_logger
from app.services.db import (
    attach_simkl_id,
    cache_fallback_ids,
    cache_ids,
    db,
    fribb_row,
    get_cached_ids,
    get_cached_ids_by_anilist,
    get_cached_ids_by_mal,
    get_cached_ids_by_simkl,
    id_cache_collection,
    id_fallback_misses_collection,
    ids_contradict,
    is_fallback_miss,
    is_listed_elsewhere,
    mark_ids_checked,
    record_fallback_miss,
)
from app.services.http import get_client
from config import Config, kitsu_login_enabled

from .answers import check_answered_id, check_arm_answer
from .constants import ANIZP_API, ARM_API, KITSU_MAPPINGS_API, MALSYNC_API, TIMEOUT
from .fribb import ensure_fribb_mappings
from .remote import (
    _try_anizp,
    _try_arm,
    _try_fribb,
    fetch_anime_info_by_anilist_id,
    fetch_anime_info_by_mal_id,
    fribb_ids,
    normalize_canonical_format,
    search_kitsu_by_title,
)

logger = get_logger("idmap")


async def resolve(kitsu_id: str) -> tuple[str | None, str | None]:
    """
    Returns (mal_id, anilist_id) for a given kitsu_id.
    Checks the saved matches, then the local Fribb list. ARM, ani.zip and Kitsu are only asked for what is
    still missing, and an answer that contradicts an ID already found is not used.
    """
    if not kitsu_id:
        return None, None
    if isinstance(kitsu_id, str):
        kitsu_id = kitsu_id.replace("kitsu:", "").strip()

    cached = get_cached_ids(kitsu_id) or {}
    saved = (cached.get("mal_id"), cached.get("anilist_id"))
    listed = fribb_ids(kitsu_id) if cached.get("is_fallback") or not all(saved) else (None, None)
    if all(saved) or cached.get("is_fallback"):
        if not (cached.get("is_fallback") and any(listed)):
            return saved
        cached, saved = {}, (None, None)  # Fribb knows the show now, so the title guess is no longer needed

    found = _merge_ids("Fribb", kitsu_id, saved, listed)
    art = {}
    used_login = source_failed = False
    checked_until = cached.get("ids_checked_until")
    look_outside = not all(found) and not (checked_until and checked_until > datetime.now(UTC).replace(tzinfo=None))
    if look_outside:
        client = get_client()
        for name, fn in (
            ("ARM", _try_arm), ("ani.zip", _try_anizp), ("Fribb", _try_fribb), ("Kitsu", _try_kitsu_own_mappings)
        ):
            try:
                mal_id, anilist_id, *extra = await fn(client, kitsu_id)
            except Exception as e:
                logger.warning("%s failed for kitsu_id=%s: %s, trying next", name, kitsu_id, type(e).__name__)
                # 404 only means the source doesn't know this show.
                source_failed |= getattr(getattr(e, "response", None), "status_code", None) != 404
                continue
            if name == "Kitsu":
                used_login = extra[0]
            elif extra and not ids_contradict(found, (mal_id, anilist_id)):
                art = extra[0]
            found = _merge_ids(name, kitsu_id, found, (mal_id, anilist_id))
            if all(found):
                break
        if any(found) and not all(found):
            found = await _complete_from_trackers(client, kitsu_id, *found)

    if found != saved or art:
        found = cache_ids(kitsu_id, *found, **art)
        if used_login and str(kitsu_id).isdigit():
            id_cache_collection.update_one({"kitsu_id": int(kitsu_id)}, {"$set": {"kitsu_nsfw": True}})
    if look_outside and not all(found) and (cached or any(found)):
        mark_ids_checked(kitsu_id, hours=1 if source_failed else 24)
    return found


def _merge_ids(source: str, kitsu_id: str, found: tuple, answer: tuple) -> tuple[str | None, str | None]:
    """Fill the gaps in (mal_id, anilist_id) from an answer, unless it contradicts what was found before."""
    if ids_contradict(found, answer):
        logger.warning("Ignoring %s for kitsu_id=%s: mal=%s anilist=%s contradicts mal=%s anilist=%s",
                       source, kitsu_id, *answer, *found)
        return found
    # An ID Fribb lists under another show is that show's.
    answer = tuple(
        None if is_listed_elsewhere(field, value, kitsu_id) else value
        for field, value in zip(("mal_id", "anilist_id"), answer, strict=True)
    )
    return found[0] or answer[0], found[1] or answer[1]


async def _complete_from_trackers(client, kitsu_id: str, mal_id: str | None, anilist_id: str | None) -> tuple:
    """Look for the missing MAL or AniList ID by the one we have: ARM, then the MAL link on AniList itself."""
    mal_known, anilist_known = mal_id, anilist_id
    mal_id, anilist_id = await _complete_mal_anilist_pair(client, mal_id, anilist_id)
    if not mal_id:
        mal_id = (await fetch_anime_info_by_anilist_id(anilist_id) or {}).get("mal_id")
    elif not anilist_id:
        anilist_id = (await fetch_anime_info_by_mal_id(mal_id) or {}).get("anilist_id")
    # The other tracker can count this show as part of one that has its own Kitsu entry.
    field, value = ("anilist_id", anilist_id) if mal_known else ("mal_id", mal_id)
    if is_listed_elsewhere(field, value, kitsu_id):
        return mal_known, anilist_known
    return mal_id, anilist_id


async def _complete_mal_anilist_pair(client, mal_id: str | None, anilist_id: str | None) -> tuple[str | None, str | None]:
    """Fill in whichever of MAL / AniList is missing via ARM. Returns the pair unchanged on any failure."""
    try:
        if anilist_id and not mal_id:
            params = {"source": "anilist", "id": anilist_id, "include": "anilist,myanimelist"}
            resp = await client.get(ARM_API, params=params, timeout=TIMEOUT)
            if resp.status_code == 200:
                found = check_arm_answer(resp.json(), "anilist", anilist_id).get("myanimelist")
                mal_id = str(found) if found else None
        elif mal_id and not anilist_id:
            params = {"source": "myanimelist", "id": mal_id, "include": "anilist,myanimelist"}
            resp = await client.get(ARM_API, params=params, timeout=TIMEOUT)
            if resp.status_code == 200:
                found = check_arm_answer(resp.json(), "myanimelist", mal_id).get("anilist")
                anilist_id = str(found) if found else None
    except Exception as e:
        logger.warning("Could not complete MAL/AniList pair (mal=%s anilist=%s): %s", mal_id, anilist_id, type(e).__name__)
    return mal_id, anilist_id


async def _try_kitsu_own_mappings(client, kitsu_id: str) -> tuple[str | None, str | None, bool]:
    """(mal_id, anilist_id, used_login) from GET /anime/{id}/mappings on Kitsu."""
    if not str(kitsu_id).isdigit() or len(str(kitsu_id)) > 12:
        return None, None, False
    url = f"{Config.KITSU_API_BASE}/anime/{kitsu_id}/mappings"
    params = {"page[limit]": 20}
    used_login = False
    async with _KITSU_MAPPINGS_SEMAPHORE:
        resp = await client.get(url, params=params, headers={"Accept": "application/vnd.api+json"}, timeout=TIMEOUT)
        data = resp.json().get("data") if resp.status_code == 200 else None
        if not data and kitsu_login_enabled():
            from app.services.kitsu_auth import kitsu_authed_get

            authed = await kitsu_authed_get(url, params=params, timeout=TIMEOUT)
            if authed is not None and authed.status_code == 200:
                data = authed.json().get("data")
                used_login = bool(data)
    if not data and (resp.status_code == 429 or resp.status_code >= 500):
        resp.raise_for_status()
    mal_id = anilist_id = None
    for m in data or []:
        attrs = (m or {}).get("attributes") or {}
        ext = str(attrs.get("externalId") or "")
        if not ext.isdigit():
            continue
        if attrs.get("externalSite") == "myanimelist/anime" and not mal_id:
            mal_id = ext
        elif attrs.get("externalSite") == "anilist/anime" and not anilist_id:
            anilist_id = ext
    return mal_id, anilist_id, used_login


async def _verified_title_fallback(
    info: dict | None,
    mal_id: str | None = None,
    anilist_id: str | None = None,
    simkl_id: str | None = None,
    source: str = "mal",
    source_id: str = "",
) -> str | None:
    if not info:
        if source and source_id:
            # AniList/MAL lookups fail transiently (rate limits, timeouts): retry sooner
            record_fallback_miss(source, source_id, "No info retrieved", ttl_hours=1)
        return None

    # Step 1: Search Kitsu using deterministic metadata gates
    kitsu_id = await search_kitsu_by_title(info)
    if not kitsu_id:
        if source and source_id:
            record_fallback_miss(source, source_id, "No candidate passed Kitsu gates")
        return None

    client = get_client()

    # Step 2: Authoritative forward validation:
    # Query Fribb -> ARM -> ani.zip DIRECTLY, bypassing local id_cache!
    # This prevents confirming or sealing a pre-poisoned local cache document.
    auth_mal = None
    auth_al = None
    check_failed = False
    for name, fn in [("Fribb", _try_fribb), ("ARM", _try_arm), ("ani.zip", _try_anizp)]:
        try:
            m, a, *_ = await fn(client, kitsu_id)
            # Unfiltered: an ID that belongs to another show is a reason to reject the candidate.
            if not ids_contradict((auth_mal, auth_al), (m, a)):
                auth_mal, auth_al = auth_mal or m, auth_al or a
            # Stop once every ID we know can be compared.
            if (auth_mal or not mal_id) and (auth_al or not anilist_id) and (auth_mal or auth_al):
                break
        except Exception as e:
            check_failed = True
            logger.warning("Authoritative forward check %s failed for kitsu_id=%s: %s", name, kitsu_id, type(e).__name__)

    # Decision 1: Candidate is authoritatively mapped to another anime in authoritative DBs
    if auth_mal or auth_al:
        mal_conflict = mal_id and auth_mal and str(auth_mal) != str(mal_id)
        al_conflict = anilist_id and auth_al and str(auth_al) != str(anilist_id)
        if mal_conflict or al_conflict:
            logger.warning(
                "Rejecting title fallback kitsu_id=%s: candidate authoritatively belongs to mal=%s anilist=%s (query had mal=%s al=%s)",
                kitsu_id,
                auth_mal,
                auth_al,
                mal_id,
                anilist_id,
            )
            if source and source_id:
                record_fallback_miss(
                    source,
                    source_id,
                    f"Candidate {kitsu_id} belongs to different anime (mal={auth_mal}, al={auth_al})",
                )
            return None

        # Title-only search with no IDs to verify against: reject mapped candidate
        if not mal_id and not anilist_id:
            logger.warning(
                "Rejecting title-only fallback kitsu_id=%s: candidate is mapped to mal=%s anilist=%s but query had neither",
                kitsu_id,
                auth_mal,
                auth_al,
            )
            if source and source_id:
                record_fallback_miss(source, source_id, f"Candidate {kitsu_id} already mapped")
            return None

        # No conflict is not the same as a confirmation: require at least one ID to positively match,
        # otherwise a guessed ID would be written onto an authoritative doc.
        mal_match = mal_id and auth_mal and str(auth_mal) == str(mal_id)
        al_match = anilist_id and auth_al and str(auth_al) == str(anilist_id)
        if not (mal_match or al_match):
            logger.warning(
                "Rejecting title fallback kitsu_id=%s: authoritative mal=%s anilist=%s cannot be verified against query mal=%s al=%s",
                kitsu_id,
                auth_mal,
                auth_al,
                mal_id,
                anilist_id,
            )
            if source and source_id:
                record_fallback_miss(source, source_id, f"Candidate {kitsu_id} mapping unverifiable")
            return None

        # Authoritative sources actually confirm this mapping! Safe to cache authoritatively
        final_mal = mal_id or auth_mal
        final_al = anilist_id or auth_al
        cache_ids(kitsu_id, final_mal, final_al, simkl_id=simkl_id)
        return kitsu_id

    # An upstream error means "unmapped" is unproven: the candidate may belong to another anime
    if check_failed:
        logger.warning("Skipping title fallback kitsu_id=%s: authoritative forward check incomplete", kitsu_id)
        if source and source_id:
            record_fallback_miss(source, source_id, f"Forward check for {kitsu_id} incomplete", ttl_hours=1)
        return None

    saved = get_cached_ids(kitsu_id) or {}
    if ids_contradict((saved.get("mal_id"), saved.get("anilist_id")), (mal_id, anilist_id)):
        logger.warning("Rejecting title fallback kitsu_id=%s: it is already saved as another anime", kitsu_id)
        if source and source_id:
            record_fallback_miss(source, source_id, f"Candidate {kitsu_id} belongs to different anime")
        return None

    # Decision 2: Candidate is unmapped everywhere in authoritative DBs.
    # Safe to cache as speculative fallback using insert-only protection (never overwrites existing).
    cache_fallback_ids(kitsu_id, mal_id, anilist_id, simkl_id=simkl_id)
    return kitsu_id


_KITSU_MAPPINGS_SEMAPHORE = asyncio.Semaphore(4)
_kitsu_mappings_uncertain: ContextVar[list[bool] | None] = ContextVar("_kitsu_mappings_uncertain", default=None)
# Below the 12 h discovery refresh (it runs every 11 h 55 min), so each refresh rechecks shows Kitsu lacked last time.
KITSU_MAPPING_MISS_TTL_HOURS = 11
_kitsu_lookup_bg_tasks: set = set()


async def gather_within(coros: list, timeout: float) -> list:
    """Run coros concurrently and return the results finished within `timeout` (exceptions dropped).
    Unfinished lookups keep running in the background so their answers still get cached for next time."""
    tasks = [asyncio.ensure_future(c) for c in coros]
    if not tasks:
        return []
    done, pending = await asyncio.wait(tasks, timeout=timeout)
    for t in pending:
        _kitsu_lookup_bg_tasks.add(t)
        t.add_done_callback(_kitsu_lookup_bg_tasks.discard)
    out = []
    for t in done:
        if not t.cancelled() and t.exception() is None:
            out.append(t.result())
    return out
_SITE_TO_EXTERNAL_SITE = {
    "anilist": "anilist/anime",
    "mal": "myanimelist/anime",
}


def _is_short_fallback_miss(source: str, source_id: str) -> bool:
    """True when an existing miss entry has a short (<= 1 h) TTL."""
    try:
        doc = id_fallback_misses_collection.find_one(
            {"source": str(source), "source_id": str(source_id)},
            {"updated_at": 1, "expires_at": 1},
        )
        if not doc or not doc.get("updated_at") or not doc.get("expires_at"):
            return False
        return (doc["expires_at"] - doc["updated_at"]) <= timedelta(hours=1)
    except Exception:
        return False


async def _kitsu_mappings_lookup(
    site: str,
    external_id: str,
    mal_id: str | None = None,
    anilist_id: str | None = None,
) -> tuple[str | None, bool]:
    """
    Looks up a Kitsu anime ID directly from Kitsu's official mappings endpoint.
    Returns (kitsu_id, definite): definite is False on network errors, non-200s, or parse errors.
    """
    if site not in _SITE_TO_EXTERNAL_SITE:
        return None, True
    if not external_id or not isinstance(external_id, str):
        return None, True
    external_id = external_id.strip()
    if not external_id.isdigit() or len(external_id) > 12:
        return None, True

    try:
        cached = get_cached_ids_by_anilist(external_id) if site == "anilist" else get_cached_ids_by_mal(external_id)
        kitsu_id = _local_kitsu_id(f"{site}_id", external_id, cached)
        if kitsu_id:
            return kitsu_id, True
    except Exception as e:
        logger.debug("id_cache lookup failed in kitsu_id_from_kitsu_mappings: %s", type(e).__name__)

    cache_key = f"kitsu_map_{site}"
    if is_fallback_miss(cache_key, external_id):
        return None, True

    ext_site = _SITE_TO_EXTERNAL_SITE[site]
    params = {
        "filter[externalSite]": ext_site,
        "filter[externalId]": external_id,
        "include": "item",
    }
    headers = {
        "Accept": "application/vnd.api+json",
    }

    client = get_client()
    try:
        async with _KITSU_MAPPINGS_SEMAPHORE:
            resp = await client.get(
                KITSU_MAPPINGS_API,
                params=params,
                headers=headers,
                timeout=TIMEOUT,
            )
    except Exception as e:
        logger.warning("Kitsu mappings request failed for %s:%s: %s", site, external_id, type(e).__name__)
        return None, False

    if resp.status_code != 200:
        logger.warning(
            "Kitsu mappings non-200 response for %s:%s (status %d)",
            site,
            external_id,
            resp.status_code,
        )
        return None, False

    try:
        payload = resp.json()
    except Exception as e:
        logger.warning("Kitsu mappings JSON parse error for %s:%s: %s", site, external_id, type(e).__name__)
        return None, False

    data = payload.get("data")
    if not isinstance(data, list) or not data:
        record_fallback_miss(cache_key, external_id, "No Kitsu mapping", ttl_hours=KITSU_MAPPING_MISS_TTL_HOURS)
        return None, True

    anime_id = None
    nsfw_hidden = False
    is_nsfw = False
    for mapping in data:
        if not isinstance(mapping, dict):
            continue
        attrs = mapping.get("attributes") or {}
        if attrs.get("externalSite") != ext_site or str(attrs.get("externalId")) != external_id:
            continue
        item_data = (mapping.get("relationships") or {}).get("item", {}).get("data") or {}
        if item_data.get("type") == "anime" and item_data.get("id"):
            candidate_id = str(item_data["id"])
            included = payload.get("included")
            if isinstance(included, list):
                item = next(
                    (inc for inc in included
                     if isinstance(inc, dict) and inc.get("type") == "anime" and str(inc.get("id")) == candidate_id),
                    None,
                )
                if item is not None:
                    if (item.get("attributes") or {}).get("nsfw") is True:
                        if not kitsu_login_enabled():
                            # Kitsu hides NSFW entries from anonymous requests (the anime endpoint 404s), so AniSync
                            # could not load this page anyway: don't hand out an ID that opens to an empty page.
                            logger.info("Kitsu mapping %s:%s points to NSFW-hidden kitsu:%s; ignoring", site, external_id, candidate_id)
                            nsfw_hidden = True
                            break
                        is_nsfw = True
                    anime_id = candidate_id
                    break
            else:
                anime_id = candidate_id
                break

    if not anime_id:
        reason = "Kitsu entry is NSFW-hidden" if nsfw_hidden else "No Kitsu mapping"
        record_fallback_miss(cache_key, external_id, reason, ttl_hours=KITSU_MAPPING_MISS_TTL_HOURS)
        return None, True

    resolved_mal = external_id if site == "mal" else mal_id
    resolved_al = external_id if site == "anilist" else anilist_id
    try:
        cache_ids(anime_id, resolved_mal, resolved_al)
    except Exception as e:
        logger.debug("cache_ids error in kitsu_id_from_kitsu_mappings: %s", type(e).__name__)

    if is_nsfw:
        try:
            id_cache_collection.update_one(
                {"kitsu_id": int(anime_id)},
                {"$set": {"kitsu_nsfw": True}},
            )
        except Exception as e:
            logger.debug("Failed to set kitsu_nsfw on id_cache for %s: %s", anime_id, type(e).__name__)

    logger.debug("Resolved Kitsu mapping: %s:%s → kitsu:%s%s", site, external_id, anime_id, " (nsfw)" if is_nsfw else "")
    return anime_id, True


async def kitsu_id_from_kitsu_mappings(
    site: str,
    external_id: str,
    mal_id: str | None = None,
    anilist_id: str | None = None,
) -> str | None:
    """
    Looks up a Kitsu anime ID directly from Kitsu's official mappings endpoint:
    GET https://kitsu.io/api/edge/mappings?filter[externalSite]=<site>&filter[externalId]=<id>&include=item
    Caches hits in id_cache via cache_ids.
    Records negative cache (record_fallback_miss) on confirmed misses (HTTP 200 with no mapping).
    Transient failures (network error, timeout, 429/5xx) return None with no negative cache.
    """
    kitsu_id, definite = await _kitsu_mappings_lookup(site, external_id, mal_id=mal_id, anilist_id=anilist_id)
    if not definite:
        sink = _kitsu_mappings_uncertain.get()
        if sink is not None:
            sink.append(True)
    return kitsu_id



def _local_kitsu_id(field: str, value: str, cached: dict | None) -> str | None:
    """Kitsu ID without asking outside sources: from Fribb, then a saved match, then a saved title guess."""
    cached = cached if cached and cached.get("kitsu_id") else {}
    kitsu_id = str(cached["kitsu_id"]) if cached else None
    try:
        doc = fribb_row(field, str(value))
        if doc:
            if str(doc["kitsu_id"]) != kitsu_id or cached.get("is_fallback"):
                cache_ids(doc["kitsu_id"], doc.get("mal_id"), doc.get("anilist_id"))
            return str(doc["kitsu_id"])
        if cached.get("is_fallback") and any(listed := fribb_ids(kitsu_id)):
            # Fribb knows the guessed show now, and it isn't this one.
            cache_ids(kitsu_id, *listed)
            return None
    except Exception as e:
        logger.warning("Could not read Fribb for %s=%s: %s", field, value, type(e).__name__)
    return kitsu_id


async def resolve_mal_to_kitsu(mal_id: str) -> str | None:
    if not mal_id:
        return None
    if isinstance(mal_id, str):
        mal_id = mal_id.replace("mal:", "").strip()
    cached = get_cached_ids_by_mal(mal_id)
    kitsu_id = _local_kitsu_id("mal_id", mal_id, cached)
    if kitsu_id:
        return kitsu_id
    if is_fallback_miss("mal_chain", mal_id):
        return None

    client = get_client()
    discovered_anilist_id = None
    uncertain = False

    # Try ARM API
    try:
        resp = await client.get(
            ARM_API,
            params={"source": "myanimelist", "id": mal_id, "include": "kitsu,anilist,myanimelist"},
            timeout=TIMEOUT,
        )
        if resp.status_code == 200:
            data = check_arm_answer(resp.json(), "myanimelist", mal_id)
            if data:
                kitsu_id = str(data["kitsu"]) if data.get("kitsu") else None
                anilist_id = str(data["anilist"]) if data.get("anilist") else None
                if anilist_id:
                    discovered_anilist_id = anilist_id
                if kitsu_id:
                    cache_ids(kitsu_id, mal_id, anilist_id)
                    return kitsu_id
        elif resp.status_code != 404:
            uncertain = True
    except Exception as e:
        uncertain = True
        logger.warning("ARM mal->kitsu failed for mal_id=%s: %s", mal_id, type(e).__name__)

    # Fribb again, now making sure the list is loaded and up to date (it's empty on a new install)
    try:
        await ensure_fribb_mappings(client)
        doc = fribb_row("mal_id", str(mal_id))
        if doc:
            kitsu_id = str(doc["kitsu_id"]) if doc.get("kitsu_id") else None
            anilist_id = str(doc["anilist_id"]) if doc.get("anilist_id") else None
            if anilist_id:
                discovered_anilist_id = anilist_id
            if kitsu_id:
                cache_ids(kitsu_id, mal_id, anilist_id)
                return kitsu_id
    except Exception as e:
        uncertain = True
        logger.warning("Fribb mal->kitsu failed for mal_id=%s: %s", mal_id, type(e).__name__)

    # Try MAL-Sync API
    try:
        resp = await client.get(f"{MALSYNC_API}/{mal_id}", timeout=TIMEOUT)
        if resp.status_code == 200:
            data = resp.json()
            check_answered_id("MAL-Sync", data.get("id"), mal_id)
            sites = data.get("Sites", {})
            kitsu_sites = sites.get("Kitsu", {})
            kitsu_id = None
            for _k, v in kitsu_sites.items():
                if v.get("id"):
                    kitsu_id = str(v["id"])
                    break
            anilist_id = str(data.get("anilistId")) if data.get("anilistId") else None
            if anilist_id:
                discovered_anilist_id = anilist_id
            if kitsu_id:
                cache_ids(kitsu_id, mal_id, anilist_id)
                return kitsu_id
        elif resp.status_code != 404:
            uncertain = True
    except Exception as e:
        uncertain = True
        logger.warning("MAL-Sync mal->kitsu failed for mal_id=%s: %s", mal_id, type(e).__name__)

    # Try official Kitsu mappings endpoint before title fallback
    kitsu_uncertain: list[bool] = []
    sink_token = _kitsu_mappings_uncertain.set(kitsu_uncertain)
    try:
        k_id = await kitsu_id_from_kitsu_mappings("mal", mal_id, anilist_id=discovered_anilist_id)
        if k_id:
            return k_id
        if discovered_anilist_id:
            k_id = await kitsu_id_from_kitsu_mappings("anilist", discovered_anilist_id, mal_id=mal_id)
            if k_id:
                return k_id
    finally:
        _kitsu_mappings_uncertain.reset(sink_token)
    if kitsu_uncertain:
        uncertain = True

    # Try Title-based fallback (skipped while a negative-cache entry is active)
    if is_fallback_miss("mal", mal_id):
        if _is_short_fallback_miss("mal", mal_id):
            uncertain = True
    else:
        try:
            info = await fetch_anime_info_by_mal_id(mal_id)
            if info:
                al_id = info.get("anilist_id")
                kitsu_id = await _verified_title_fallback(
                    info, mal_id=mal_id, anilist_id=al_id, source="mal", source_id=mal_id
                )
                if kitsu_id:
                    return kitsu_id
                if _is_short_fallback_miss("mal", mal_id):
                    uncertain = True
            else:
                record_fallback_miss("mal", mal_id, "No info from AniList or MAL", ttl_hours=1)
                uncertain = True
        except Exception as e:
            uncertain = True
            logger.debug("Title fallback failed for mal_id=%s: %s", mal_id, type(e).__name__)

    record_fallback_miss(
        "mal_chain",
        mal_id,
        "Uncertain chain miss" if uncertain else "No Kitsu mapping",
        ttl_hours=1 if uncertain else 24,
    )
    return None


async def resolve_anilist_to_kitsu(anilist_id: str) -> str | None:
    if not anilist_id:
        return None
    if isinstance(anilist_id, str):
        anilist_id = anilist_id.replace("anilist:", "").strip()
    cached = get_cached_ids_by_anilist(anilist_id)
    kitsu_id = _local_kitsu_id("anilist_id", anilist_id, cached)
    if kitsu_id:
        return kitsu_id
    if is_fallback_miss("anilist_chain", anilist_id):
        return None

    client = get_client()
    discovered_mal_id = None
    uncertain = False

    # Try ARM API
    try:
        resp = await client.get(
            ARM_API,
            params={"source": "anilist", "id": anilist_id, "include": "kitsu,anilist,myanimelist"},
            timeout=TIMEOUT,
        )
        if resp.status_code == 200:
            data = check_arm_answer(resp.json(), "anilist", anilist_id)
            if data:
                kitsu_id = str(data["kitsu"]) if data.get("kitsu") else None
                mal_id = str(data["myanimelist"]) if data.get("myanimelist") else None
                if mal_id:
                    discovered_mal_id = mal_id
                if kitsu_id:
                    cache_ids(kitsu_id, mal_id, anilist_id)
                    return kitsu_id
        elif resp.status_code != 404:
            uncertain = True
    except Exception as e:
        uncertain = True
        logger.warning("ARM anilist->kitsu failed for anilist_id=%s: %s", anilist_id, type(e).__name__)

    # Try ani.zip API
    try:
        resp = await client.get(ANIZP_API, params={"anilist_id": anilist_id}, timeout=TIMEOUT)
        if resp.status_code == 200:
            mappings = resp.json().get("mappings") or {}
            check_answered_id("ani.zip", mappings.get("anilist_id"), anilist_id)
            kitsu_id = str(mappings["kitsu_id"]) if mappings.get("kitsu_id") else None
            mal_id = str(mappings["mal_id"]) if mappings.get("mal_id") else None
            imdb_id = str(mappings.get("imdb_id")) if mappings.get("imdb_id") else None
            tmdb_id = str(mappings.get("themoviedb_id")) if mappings.get("themoviedb_id") else None
            tvdb_id = str(mappings.get("thetvdb_id")) if mappings.get("thetvdb_id") else None
            if mal_id:
                discovered_mal_id = mal_id
            if kitsu_id:
                cache_ids(
                    kitsu_id=kitsu_id,
                    mal_id=mal_id,
                    anilist_id=anilist_id,
                    imdb_id=imdb_id,
                    tmdb_id=tmdb_id,
                    tvdb_id=tvdb_id,
                )
                return kitsu_id
        elif resp.status_code != 404:
            uncertain = True
    except Exception as e:
        uncertain = True
        logger.warning("ani.zip anilist->kitsu failed for anilist_id=%s: %s", anilist_id, type(e).__name__)

    # Fribb again, now making sure the list is loaded and up to date (it's empty on a new install)
    try:
        await ensure_fribb_mappings(client)
        doc = fribb_row("anilist_id", str(anilist_id))
        if doc:
            kitsu_id = str(doc["kitsu_id"]) if doc.get("kitsu_id") else None
            mal_id = str(doc["mal_id"]) if doc.get("mal_id") else None
            if mal_id:
                discovered_mal_id = mal_id
            if kitsu_id:
                cache_ids(kitsu_id, mal_id, anilist_id)
                return kitsu_id
    except Exception as e:
        uncertain = True
        logger.warning("Fribb anilist->kitsu failed for anilist_id=%s: %s", anilist_id, type(e).__name__)

    # Try official Kitsu mappings endpoint before title fallback
    kitsu_uncertain: list[bool] = []
    sink_token = _kitsu_mappings_uncertain.set(kitsu_uncertain)
    try:
        k_id = await kitsu_id_from_kitsu_mappings("anilist", anilist_id, mal_id=discovered_mal_id)
        if k_id:
            return k_id
        if discovered_mal_id:
            k_id = await kitsu_id_from_kitsu_mappings("mal", discovered_mal_id, anilist_id=anilist_id)
            if k_id:
                return k_id
    finally:
        _kitsu_mappings_uncertain.reset(sink_token)
    if kitsu_uncertain:
        uncertain = True

    # Try Title-based fallback (skipped while a negative-cache entry is active)
    if is_fallback_miss("anilist", anilist_id):
        if _is_short_fallback_miss("anilist", anilist_id):
            uncertain = True
    else:
        try:
            info = await fetch_anime_info_by_anilist_id(anilist_id)
            if info:
                m_id = info.get("mal_id")
                kitsu_id = await _verified_title_fallback(
                    info, mal_id=m_id, anilist_id=anilist_id, source="anilist", source_id=anilist_id
                )
                if kitsu_id:
                    return kitsu_id
                if _is_short_fallback_miss("anilist", anilist_id):
                    uncertain = True
            else:
                record_fallback_miss("anilist", anilist_id, "No info from AniList", ttl_hours=1)
                uncertain = True
        except Exception as e:
            uncertain = True
            logger.debug("Title fallback failed for anilist_id=%s: %s", anilist_id, type(e).__name__)

    record_fallback_miss(
        "anilist_chain",
        anilist_id,
        "Uncertain chain miss" if uncertain else "No Kitsu mapping",
        ttl_hours=1 if uncertain else 24,
    )
    return None


async def resolve_simkl_to_kitsu(simkl_id: str) -> str | None:
    if not simkl_id:
        return None
    if isinstance(simkl_id, str):
        simkl_id = simkl_id.replace("simkl:", "").strip()
    cached = get_cached_ids_by_simkl(simkl_id)
    if cached and cached.get("kitsu_id") and not cached.get("is_fallback"):
        return str(cached["kitsu_id"])

    # Fallback 1: Local User Watchlist Cache
    try:
        # Search in user_watchlist_cache for any document containing this simkl ID
        simkl_id_int = int(simkl_id) if simkl_id.isdigit() else None
        query_or = [{"data.anime.ids.simkl": simkl_id}, {"data.ids.simkl": simkl_id}]
        if simkl_id_int is not None:
            query_or.extend([{"data.anime.ids.simkl": simkl_id_int}, {"data.ids.simkl": simkl_id_int}])

        doc = db.user_watchlist_cache.find_one({"tracker": "simkl", "$or": query_or})
        if doc:
            items = doc.get("data", [])
            for item in items:
                show_obj = item.get("anime") or item.get("show") or item
                ids = show_obj.get("ids") or {}
                if str(ids.get("simkl")) == str(simkl_id):
                    kitsu_id = str(ids.get("kitsu") or "") or None
                    mal_id = str(ids.get("mal") or "") or None
                    anilist_id = str(ids.get("anilist") or "") or None

                    if not kitsu_id:
                        if mal_id:
                            kitsu_id = await resolve_mal_to_kitsu(mal_id)
                        elif anilist_id:
                            kitsu_id = await resolve_anilist_to_kitsu(anilist_id)

                    if kitsu_id:
                        if ids.get("kitsu"):
                            # Simkl itself supplied the Kitsu mapping
                            cache_ids(kitsu_id, mal_id, anilist_id, simkl_id)
                        else:
                            # Derived via resolver (possibly a title fallback): never re-assert it as authoritative
                            attach_simkl_id(kitsu_id, simkl_id, mal_id, anilist_id)
                        return kitsu_id
    except Exception as e:
        logger.warning("Failed to resolve simkl_id=%s via user watchlist cache: %s", simkl_id, type(e).__name__)

    # Fallback 1.5: Local Fribb Mappings Database
    try:
        simkl_id_int = int(simkl_id) if simkl_id.isdigit() else None
        f_query = [{"simkl_id": str(simkl_id)}]
        if simkl_id_int is not None:
            f_query.append({"simkl_id": simkl_id_int})
        fribb_doc = db.fribb_mappings.find_one({"$or": f_query})
        if fribb_doc and fribb_doc.get("kitsu_id"):
            kid = str(fribb_doc["kitsu_id"])
            mid = fribb_doc.get("mal_id")
            aid = fribb_doc.get("anilist_id")
            cache_ids(kid, mid, aid, simkl_id)
            return kid
    except Exception as e:
        logger.warning("Failed to resolve simkl_id=%s via fribb_mappings: %s", simkl_id, type(e).__name__)

    if cached and cached.get("kitsu_id"):
        # A title guess: usable until Fribb knows the guessed show, as the Simkl ID isn't on it.
        if not any(fribb_ids(str(cached["kitsu_id"]))):
            return str(cached["kitsu_id"])

    # Fallback 2: Simkl API lookup. A negative-cache entry is only ever recorded by the title-only
    # branch below, i.e. after Simkl returned no usable IDs, so it is safe to skip the API call here.
    if is_fallback_miss("simkl", simkl_id):
        return None
    try:
        from app.api.simkl import get_anime

        data = await get_anime(simkl_id)
        if data is not None:
            ids = data.get("ids") or {}
            check_answered_id("Simkl", ids.get("simkl"), simkl_id)

            simkl_id_val = str(ids.get("simkl") or simkl_id)
            kitsu_id = str(ids.get("kitsu") or "") or None
            mal_id = str(ids.get("mal") or "") or None
            anilist_id = str(ids.get("anilist") or "") or None

            if not kitsu_id:
                if mal_id:
                    kitsu_id = await resolve_mal_to_kitsu(mal_id)
                elif anilist_id:
                    kitsu_id = await resolve_anilist_to_kitsu(anilist_id)
                else:
                    title = data.get("title") or data.get("en_title")
                    if title:
                        alt_titles = []
                        if data.get("title"):
                            alt_titles.append(data["title"])
                        if data.get("en_title"):
                            alt_titles.append(data["en_title"])
                        simkl_year = data.get("year")
                        simkl_eps = data.get("total_episodes")
                        simkl_fmt = normalize_canonical_format(data.get("anime_type"))
                        simkl_info = {
                            "titles": alt_titles,
                            "format": simkl_fmt,
                            "year": simkl_year,
                            "episodes": simkl_eps,
                        }
                        kitsu_id = await _verified_title_fallback(
                            simkl_info,
                            simkl_id=simkl_id_val,
                            source="simkl",
                            source_id=simkl_id,
                        )

            if kitsu_id:
                if ids.get("kitsu"):
                    # Simkl itself supplied the Kitsu mapping
                    cache_ids(kitsu_id, mal_id, anilist_id, simkl_id_val)
                else:
                    # Derived via resolver or title fallback: never re-assert it as authoritative
                    attach_simkl_id(kitsu_id, simkl_id_val, mal_id, anilist_id)
                return kitsu_id
    except Exception as e:
        logger.warning("Simkl to kitsu resolution failed for simkl_id=%s: %s", simkl_id, type(e).__name__)

    return None


async def bulk_resolve_to_kitsu(
    mal_ids: list[str] = None, anilist_ids: list[str] = None, simkl_ids: list[str] = None, skip_external: bool = False
) -> dict:
    """
    Returns a dict mapping (mal_id/anilist_id/simkl_id) -> kitsu_id.
    """
    resolved = bulk_resolve_to_kitsu_local(mal_ids, anilist_ids, simkl_ids)
    if resolved is None:
        return {}
    if skip_external:
        return resolved
    return await _bulk_resolve_external(resolved, mal_ids, anilist_ids, simkl_ids)


def bulk_resolve_to_kitsu_local(
    mal_ids: list[str] = None, anilist_ids: list[str] = None, simkl_ids: list[str] = None
) -> dict | None:
    """
    The local part of bulk_resolve_to_kitsu (fribb_mappings, then id_cache). Synchronous
    PyMongo; call it through asyncio.to_thread from request code. None means no ids.
    For Simkl IDs a saved match comes first: those are from Simkl itself.
    """
    mal_ids, anilist_ids, simkl_ids = ([str(x) for x in ids or []] for ids in (mal_ids, anilist_ids, simkl_ids))
    simkl_values = simkl_ids + [int(x) for x in simkl_ids if x.isdigit()]
    wanted = {"mal_id": mal_ids, "anilist_id": anilist_ids, "simkl_id": simkl_values}
    query = [{field: {"$in": values}} for field, values in wanted.items() if values]
    if not query:
        return None

    resolved = {}

    def add(row: dict, fields: tuple, k_id: str) -> None:
        for field in fields:
            if row.get(field):
                resolved.setdefault(f"{field.removesuffix('_id')}:{row[field]}", k_id)

    saved_query = query + [{f"other_parts.{field}": {"$in": values}} for field, values in wanted.items() if values]
    if simkl_values:
        saved_query.append({"simkl": {"$in": simkl_values}})
    docs = []
    try:
        docs = [doc for doc in id_cache_collection.find({"$or": saved_query}) if doc.get("kitsu_id")]
    except Exception as e:
        logger.error("bulk_resolve_to_kitsu: id_cache query failed: %s", type(e).__name__)

    # The first match for an ID wins: Fribb, saved matches, other parts of a show, title guesses.
    guesses = {doc["kitsu_id"]: doc for doc in docs if doc.get("is_fallback")}
    docs = [doc for doc in docs if not doc.get("is_fallback")]
    for doc in docs:
        add(doc, ("simkl_id", "simkl"), str(doc["kitsu_id"]))
    try:
        for doc in db.fribb_mappings.find({"$or": query}).sort("kitsu_id", 1):
            add(doc, ("mal_id", "anilist_id", "simkl_id"), str(doc["kitsu_id"]))
    except Exception as e:
        logger.error("bulk_resolve_to_kitsu: fribb query failed: %s", type(e).__name__)

    for doc in docs:
        add(doc, ("mal_id", "anilist_id"), str(doc["kitsu_id"]))
    for doc in docs:
        for part in doc.get("other_parts") or []:
            add(part, ("mal_id", "anilist_id", "simkl_id"), str(doc["kitsu_id"]))
    if guesses:
        try:
            for row in db.fribb_mappings.find({"kitsu_id": {"$in": list(guesses)}}):
                if row.get("mal_id") or row.get("anilist_id"):
                    # Fribb knows the guessed show now, and the ID isn't on it.
                    guesses.pop(row["kitsu_id"], None)
        except Exception as e:
            logger.error("bulk_resolve_to_kitsu: fribb guess check failed: %s", type(e).__name__)
    for doc in guesses.values():
        add(doc, ("mal_id", "anilist_id", "simkl_id"), str(doc["kitsu_id"]))
    return resolved


async def _bulk_resolve_external(resolved: dict, mal_ids, anilist_ids, simkl_ids) -> dict:

    # 3. Individual on-the-fly resolution
    remaining_mal = [x for x in (mal_ids or []) if f"mal:{x}" not in resolved]
    remaining_al = [x for x in (anilist_ids or []) if f"anilist:{x}" not in resolved]
    remaining_simkl = [x for x in (simkl_ids or []) if f"simkl:{x}" not in resolved]

    if remaining_mal or remaining_al or remaining_simkl:
        tasks = []
        for x in remaining_mal:

            async def resolve_one_mal(val=x):
                try:
                    kid = await resolve_mal_to_kitsu(val)
                    if kid:
                        resolved[f"mal:{val}"] = kid
                except Exception:
                    pass

            tasks.append(resolve_one_mal())
        for x in remaining_al:

            async def resolve_one_al(val=x):
                try:
                    kid = await resolve_anilist_to_kitsu(val)
                    if kid:
                        resolved[f"anilist:{val}"] = kid
                except Exception:
                    pass

            tasks.append(resolve_one_al())
        for x in remaining_simkl:

            async def resolve_one_simkl(val=x):
                try:
                    kid = await resolve_simkl_to_kitsu(val)
                    if kid:
                        resolved[f"simkl:{val}"] = kid
                except Exception:
                    pass

            tasks.append(resolve_one_simkl())

        if tasks:
            await asyncio.gather(*tasks)

    return resolved

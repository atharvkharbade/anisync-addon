"""TMDB person IDs for a show's credits, so Nuvio can open its person page from the cast row."""
import asyncio
import unicodedata
from datetime import UTC, datetime, timedelta
from re import findall, sub

from app.lib.log import get_logger
from app.services.db import db
from app.services.http import get_client
from config import Config

logger = get_logger("meta")
CACHE = "tmdb_credits_cache"
SEARCH_CACHE = "tmdb_person_search_cache"
FOUND_DAYS = 14
MISSING_DAYS = 7
SEARCH_FOUND_DAYS = 30
SEARCH_MISSING_DAYS = 7
MAX_PERSON_SEARCHES = 6
PEOPLE_FIELDS = ("cast", "directors", "writers")
_FIELD_DEPARTMENTS = {"cast": "Acting", "directors": "Directing", "writers": "Writing"}
_inflight: dict[str, asyncio.Task] = {}
_search_inflight: dict[str, asyncio.Task] = {}
_slots = asyncio.Semaphore(4)


def has_credentials() -> bool:
    return bool(Config.TMDB_READ_TOKEN or Config.TMDB_API_KEY)


def name_key(name) -> str:
    """Match names regardless of case, accents, long-vowel spelling, punctuation and name order."""
    if not isinstance(name, str):
        return ""
    plain = unicodedata.normalize("NFKD", name).encode("ascii", "ignore").decode().lower()
    # Japanese long vowels are written "Yuuki", "Yūki" or "Yuki", and "Kouki" for "Kōki".
    return " ".join(sorted(sub(r"([aeiu])\1|o[ou]", lambda m: m[0][0], word) for word in findall(r"[a-z0-9]+", plain)))


def person_index(payload: dict) -> dict[str, int]:
    """Map each name to its TMDB person ID, leaving out names two different people share."""
    found: dict[str, set[int]] = {}
    for group in ("cast", "crew"):
        for person in payload.get(group) or []:
            if not isinstance(person, dict):
                continue
            person_id, key = person.get("id"), name_key(person.get("name"))
            if type(person_id) is int and person_id > 0 and key:
                found.setdefault(key, set()).add(person_id)
    return {key: ids.pop() for key, ids in found.items() if len(ids) == 1}


def tmdb_ref(kitsu_id, is_movie: bool) -> str | None:
    """The show's TMDB ID as "tv:<id>" or "movie:<id>", from the anime mapping table."""
    field = "tmdb_movie_id" if is_movie else "tmdb_tv_id"
    try:
        doc = db.get_collection("fribb_mappings").find_one(
            {"kitsu_id": {"$in": [str(kitsu_id), _int(kitsu_id)]}, field: {"$nin": [None, ""]}}, {field: 1},
        )
    except Exception as exc:
        logger.warning("TMDB credits mapping lookup failed: %s", type(exc).__name__)
        return None
    value = str((doc or {}).get(field) or "")
    return f"{'movie' if is_movie else 'tv'}:{value}" if value.isdigit() and value != "0" else None


def _int(value):
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _cached(ref: str) -> dict[str, int] | None:
    doc = db.get_collection(CACHE).find_one({"_id": ref, "expires_at": {"$gt": datetime.now(UTC)}})
    return doc["people"] if doc else None


async def _fetch(ref: str) -> dict[str, int]:
    media, _, tmdb_id = ref.partition(":")
    path = f"/tv/{tmdb_id}/aggregate_credits" if media == "tv" else f"/movie/{tmdb_id}/credits"
    token, key = Config.TMDB_READ_TOKEN, Config.TMDB_API_KEY
    async with _slots:
        response = await get_client().get(
            f"https://api.themoviedb.org/3{path}",
            headers={"Authorization": f"Bearer {token}"} if token else {},
            params=None if token else {"api_key": key},
            timeout=10,
        )
    if response.status_code == 404:
        people, days = {}, MISSING_DAYS
    else:
        response.raise_for_status()
        payload = response.json()
        people, days = person_index(payload if isinstance(payload, dict) else {}), FOUND_DAYS
    await asyncio.to_thread(
        db.get_collection(CACHE).update_one,
        {"_id": ref},
        {"$set": {"people": people, "expires_at": datetime.now(UTC) + timedelta(days=days)}},
        upsert=True,
    )
    return people


def _start(ref: str) -> asyncio.Task:
    task = _inflight.get(ref)
    if task is None or task.done():
        task = asyncio.create_task(_fetch(ref))
        _inflight[ref] = task
        task.add_done_callback(lambda done: (_inflight.pop(ref, None), done.cancelled() or done.exception()))
    return task


async def fetch_person_ids(kitsu_id, is_movie: bool, wait: float) -> tuple[dict[str, int] | None, bool]:
    """Fetch TMDB person ID index for a show within ``wait`` seconds.

    Returns ``(people, ok)`` where ``ok`` is False on timeout or transient error so the caller can
    mark the meta response degraded instead of caching it for 24h.
    """
    if not has_credentials():
        return None, True
    try:
        ref = await asyncio.to_thread(tmdb_ref, kitsu_id, is_movie)
        if not ref:
            return None, True
        people = await asyncio.to_thread(_cached, ref)
        if people is None:
            # Shielded: a slow TMDB answer still lands in the cache for the next request.
            people = await asyncio.wait_for(asyncio.shield(_start(ref)), timeout=wait)
        return people, True
    except TimeoutError:
        return None, False
    except Exception as exc:
        logger.warning("TMDB credits unavailable: %s", type(exc).__name__)
        return None, False


def apply_person_ids(meta: dict, people: dict[str, int] | None) -> None:
    """Attach TMDB person IDs to ``meta['app_extras']`` cast/director/writer entries."""
    extras = meta.get("app_extras")
    if not people or not isinstance(extras, dict):
        return
    for field in PEOPLE_FIELDS:
        for person in extras.get(field) or []:
            if isinstance(person, dict) and "tmdbId" not in person:
                person_id = people.get(name_key(person.get("name")))
                if person_id:
                    person["tmdbId"] = person_id


async def add_person_ids(meta: dict, kitsu_id, is_movie: bool, wait: float) -> bool:
    """Add tmdbId to the meta's app_extras people. Returns False when TMDB failed or timed out."""
    extras = meta.get("app_extras")
    if not has_credentials() or not isinstance(extras, dict) or not any(extras.get(field) for field in PEOPLE_FIELDS):
        return True
    people, ok = await fetch_person_ids(kitsu_id, is_movie, wait)
    if people:
        apply_person_ids(meta, people)
    return ok


def _has_anime_credit(person: dict) -> bool:
    for title in person.get("known_for") or []:
        if not isinstance(title, dict):
            continue
        genres = title.get("genre_ids") or []
        if 16 in genres or title.get("original_language") == "ja":
            return True
    return False


def _search_matches(payload: dict, target_key: str) -> list[dict]:
    by_id: dict[int, dict] = {}
    for item in payload.get("results") or []:
        if not isinstance(item, dict):
            continue
        person_id = item.get("id")
        if type(person_id) is not int or person_id <= 0 or name_key(item.get("name")) != target_key:
            continue
        if person_id not in by_id:
            by_id[person_id] = {
                "id": person_id,
                "dept": item.get("known_for_department"),
                "anime": _has_anime_credit(item),
            }
    return list(by_id.values())


def _pick_person_id(matches: list[dict], expected_dept: str) -> int | None:
    if not matches:
        return None
    if len(matches) == 1:
        person_id = matches[0].get("id")
        return person_id if type(person_id) is int and person_id > 0 else None
    dept_matches = [m for m in matches if m.get("dept") == expected_dept]
    if len(dept_matches) == 1:
        person_id = dept_matches[0].get("id")
        return person_id if type(person_id) is int and person_id > 0 else None
    if len(dept_matches) > 1:
        anime_matches = [m for m in dept_matches if m.get("anime")]
        if len(anime_matches) == 1:
            person_id = anime_matches[0].get("id")
            return person_id if type(person_id) is int and person_id > 0 else None
    return None


def _cached_searches(keys: list[str]) -> dict[str, list[dict]]:
    if not keys:
        return {}
    now = datetime.now(UTC)
    found: dict[str, list[dict]] = {}
    for doc in db.get_collection(SEARCH_CACHE).find({"_id": {"$in": keys}, "expires_at": {"$gt": now}}):
        if isinstance(doc, dict) and isinstance(doc.get("matches"), list):
            found[doc["_id"]] = doc["matches"]
    return found


async def _search_person(target_key: str, query_name: str) -> list[dict]:
    token, key = Config.TMDB_READ_TOKEN, Config.TMDB_API_KEY
    params = {"query": query_name}
    if not token:
        params["api_key"] = key
    async with _slots:
        response = await get_client().get(
            "https://api.themoviedb.org/3/search/person",
            headers={"Authorization": f"Bearer {token}"} if token else {},
            params=params,
            timeout=10,
        )
    if response.status_code == 404:
        matches, days = [], SEARCH_MISSING_DAYS
    else:
        response.raise_for_status()
        payload = response.json()
        matches = _search_matches(payload if isinstance(payload, dict) else {}, target_key)
        days = SEARCH_FOUND_DAYS if matches else SEARCH_MISSING_DAYS
    await asyncio.to_thread(
        db.get_collection(SEARCH_CACHE).update_one,
        {"_id": target_key},
        {"$set": {"matches": matches, "expires_at": datetime.now(UTC) + timedelta(days=days)}},
        upsert=True,
    )
    return matches


def _start_search(target_key: str, query_name: str) -> asyncio.Task:
    task = _search_inflight.get(target_key)
    if task is None or task.done():
        task = asyncio.create_task(_search_person(target_key, query_name))
        _search_inflight[target_key] = task
        task.add_done_callback(lambda done: (_search_inflight.pop(target_key, None), done.cancelled() or done.exception()))
    return task


async def resolve_missing_person_ids(meta: dict, wait: float) -> bool:
    """Fill missing tmdbId on cast/directors/writers via TMDB person search within ``wait`` seconds."""
    extras = meta.get("app_extras")
    if not has_credentials() or not isinstance(extras, dict):
        return True
    missing: list[tuple[str, dict, str, str]] = []
    unique_queries: dict[str, str] = {}
    for field in PEOPLE_FIELDS:
        expected_dept = _FIELD_DEPARTMENTS[field]
        for person in extras.get(field) or []:
            if not isinstance(person, dict) or "tmdbId" in person:
                continue
            raw_name = person.get("name")
            target_key = name_key(raw_name)
            if not target_key:
                continue
            missing.append((expected_dept, person, target_key, raw_name.strip()))
            unique_queries.setdefault(target_key, raw_name.strip())
    if not unique_queries:
        return True

    try:
        resolved = await asyncio.to_thread(_cached_searches, list(unique_queries))
    except Exception as exc:
        logger.warning("TMDB person search cache read failed: %s", type(exc).__name__)
        resolved = {}

    uncached = [(key, query) for key, query in unique_queries.items() if key not in resolved]
    to_fetch = uncached[:MAX_PERSON_SEARCHES]
    # Names past the cap are looked up on the next open, so this answer must not be cached for a day.
    ok = len(uncached) <= MAX_PERSON_SEARCHES
    if to_fetch:
        tasks = {key: _start_search(key, query) for key, query in to_fetch}
        try:
            done, pending = await asyncio.wait(tasks.values(), timeout=max(0.0, wait))
            if pending:
                ok = False
            for key, task in tasks.items():
                if task in done and not task.cancelled():
                    exc = task.exception()
                    if exc is not None:
                        ok = False
                    else:
                        resolved[key] = task.result()
        except Exception as exc:
            logger.warning("TMDB person search failed: %s", type(exc).__name__)
            ok = False

    for expected_dept, person, target_key, _ in missing:
        if target_key not in resolved:
            continue
        person_id = _pick_person_id(resolved[target_key], expected_dept)
        if person_id:
            person["tmdbId"] = person_id
    return ok

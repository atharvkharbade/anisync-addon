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
FOUND_DAYS = 14
MISSING_DAYS = 7
PEOPLE_FIELDS = ("cast", "directors", "writers")
_inflight: dict[str, asyncio.Task] = {}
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

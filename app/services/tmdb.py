import asyncio
from collections import defaultdict
from datetime import UTC, datetime, timedelta

from app.lib.log import get_logger
from app.services.db import db
from app.services.http import get_client
from config import Config

CONTENT_REGIONS = (
    ("US", "United States"), ("GB", "United Kingdom"), ("CA", "Canada"), ("AU", "Australia"),
    ("IN", "India"), ("JP", "Japan"), ("DE", "Germany"), ("FR", "France"), ("ES", "Spain"),
    ("IT", "Italy"), ("BR", "Brazil"), ("MX", "Mexico"), ("KR", "South Korea"), ("PH", "Philippines"),
    ("ID", "Indonesia"), ("SG", "Singapore"), ("NL", "Netherlands"), ("SE", "Sweden"),
    ("PL", "Poland"), ("TR", "Turkey"),
)
_REGION_CODES = frozenset(code for code, _ in CONTENT_REGIONS)
_ID_FIELDS = ("kitsu_id", "mal_id", "anilist_id")
logger = get_logger("catalog")
_inflight: dict[str, asyncio.Task] = {}
_slots = asyncio.Semaphore(4)


def normalize_content_region(value: str | None) -> str:
    region = value.strip().upper() if isinstance(value, str) else ""
    return region if region in _REGION_CODES else "US"


def _parse_date(value) -> datetime | None:
    if not isinstance(value, str):
        return None
    try:
        result = datetime.fromisoformat(value)
    except ValueError:
        return None
    return result.replace(tzinfo=UTC) if result.tzinfo is None else result.astimezone(UTC)


def _normalize_dates(payload: dict) -> dict:
    dates = {}
    for entry in payload.get("results") or ():
        country = entry.get("iso_3166_1")
        if not isinstance(country, str) or len(country) != 2 or not country.isascii() or not country.isalpha():
            continue
        for release in entry.get("release_dates") or ():
            kind = release.get("type")
            released = _parse_date(release.get("release_date"))
            if type(kind) is int and 1 <= kind <= 6 and released:
                dates.setdefault(country.upper(), {}).setdefault(str(kind), []).append(released.isoformat())
    return dates


def home_release_date(dates: dict, region: str) -> datetime | None:
    if not isinstance(dates, dict):
        return None

    def earliest(groups, types):
        return min((
            date for group in groups if isinstance(group, dict) for kind in types for value in group.get(kind, ())
            if (date := _parse_date(value)) is not None
        ), default=None)

    for groups, types in (
        ([dates.get(region, {})], ("4",)),
        ([dates.get("US", {})], ("4",)),
        (dates.values(), ("4",)),
        (dates.values(), ("5", "6")),
    ):
        if released := earliest(groups, types):
            return released
    theatrical = earliest(dates.values(), ("1", "2", "3"))
    return theatrical + timedelta(days=180) if theatrical else None


def _store_release_dates(movie_id: str, dates: dict, days: int) -> None:
    now = datetime.now(UTC)
    db.tmdb_release_cache.update_one(
        {"tmdb_movie_id": movie_id},
        {"$set": {"dates": dates, "fetched_at": now, "expires_at": now + timedelta(days=days)}},
        upsert=True,
    )


async def _fetch_release_dates(movie_id: str) -> None:
    token, key = Config.TMDB_READ_TOKEN, Config.TMDB_API_KEY
    if not (token or key):
        return
    try:
        async with _slots:
            response = await get_client().get(
                f"https://api.themoviedb.org/3/movie/{movie_id}/release_dates",
                headers={"Authorization": f"Bearer {token}"} if token else {},
                params=None if token else {"api_key": key},
                timeout=10,
            )
            if response.status_code == 404:
                await asyncio.to_thread(_store_release_dates, movie_id, {}, 7)
                return
            response.raise_for_status()
            dates = _normalize_dates(response.json())
            has_home_release = any(kind in group for group in dates.values() for kind in ("4", "5", "6"))
            await asyncio.to_thread(_store_release_dates, movie_id, dates, 14 if has_home_release else 2)
    except Exception as exc:
        logger.warning("Could not refresh TMDB release dates: %s", type(exc).__name__)


def _tracker_ids(meta: dict) -> dict[str, str]:
    ids = {field: str(meta[field]) for field in _ID_FIELDS if meta.get(field)}
    item_id = str(meta.get("id") or "")
    if "kitsu_id" not in ids and item_id.startswith("kitsu:"):
        ids["kitsu_id"] = item_id.removeprefix("kitsu:")
    return {
        field: value for field, value in ids.items()
        if value.isascii() and value.isdecimal() and len(value) <= 12
    }


def _read_movie_cache(movies: list[tuple[int, dict]]) -> tuple[dict[int, str], dict[str, dict]]:
    entries = [(index, _tracker_ids(meta)) for index, meta in movies]
    by_tracker = defaultdict(set)
    for _, ids in entries:
        for field, value in ids.items():
            by_tracker[field].update((value, int(value)))
    if not by_tracker:
        return {}, {}

    clauses = [{field: {"$in": list(values)}} for field, values in by_tracker.items()]
    matches = defaultdict(set)
    for doc in db.fribb_mappings.find({"$or": clauses}, dict.fromkeys((*_ID_FIELDS, "tmdb_movie_id"), 1)):
        movie_id = str(doc.get("tmdb_movie_id") or "")
        if movie_id.isascii() and movie_id.isdecimal() and len(movie_id) <= 10 and int(movie_id) > 0:
            for field in _ID_FIELDS:
                if doc.get(field):
                    matches[field, str(doc[field])].add(movie_id)

    movie_ids = {}
    for index, ids in entries:
        candidates = set().union(*(matches[field, value] for field, value in ids.items()))
        if len(candidates) == 1:
            movie_ids[index] = candidates.pop()
    cached = {
        doc["tmdb_movie_id"]: doc
        for doc in db.tmdb_release_cache.find({"tmdb_movie_id": {"$in": list(set(movie_ids.values()))}})
    } if movie_ids else {}
    return movie_ids, cached


async def movie_release_dates(metas: list[dict], region: str) -> tuple[dict[int, datetime | None], bool]:
    if not (Config.TMDB_READ_TOKEN or Config.TMDB_API_KEY):
        return {}, False
    movies = [(index, meta) for index, meta in enumerate(metas) if meta.get("type") == "movie"]
    if not movies:
        return {}, False
    try:
        movie_ids, cached = await asyncio.to_thread(_read_movie_cache, movies)
    except Exception as exc:
        logger.warning("Could not read TMDB release dates: %s", type(exc).__name__)
        return {}, False

    now = datetime.now(UTC).replace(tzinfo=None)
    pending = False
    queued = 0
    for movie_id in dict.fromkeys(movie_ids.values()):
        doc = cached.get(movie_id)
        expiry = doc.get("expires_at") if doc else None
        if isinstance(expiry, datetime) and expiry.replace(tzinfo=None) > now:
            continue
        if movie_id not in _inflight and queued < 20:
            task = asyncio.create_task(_fetch_release_dates(movie_id))
            _inflight[movie_id] = task
            task.add_done_callback(lambda _, movie_id=movie_id: _inflight.pop(movie_id, None))
            queued += 1
        pending |= doc is None and movie_id in _inflight
    return {
        index: home_release_date(cached[movie_id].get("dates") or {}, region)
        for index, movie_id in movie_ids.items() if movie_id in cached
    }, pending

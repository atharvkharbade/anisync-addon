import asyncio
import time
from datetime import UTC, datetime, timedelta

import httpx

from app.lib.log import get_logger
from app.services.db import db
from app.services.http import get_client
from config import Config

logger = get_logger("catalog")

SUPPORTED_DUB_LANGUAGES = {
    "english": "English",
    "spanish": "Spanish",
    "german": "German",
    "french": "French",
    "italian": "Italian",
    "portuguese": "Portuguese",
}

# MyDubList GitHub endpoint for normal confidence tier (>= 2 sources or curated)
MYDUBLIST_URL_TEMPLATE = (
    "https://raw.githubusercontent.com/Joelis57/MyDubList/main/dubs/confidence/normal/dubbed_{language}.json"
)

# In-memory TTL: 6 hours
MEMORY_TTL_SECONDS = 3600 * 6
# MongoDB TTL: 1 day (aligns with MyDubList daily updates)
DB_TTL_DAYS = 1

# Memory cache: language -> (cached_at_timestamp, set_of_mal_ids)
_MEMORY_DUB_CACHE: dict[str, tuple[float, set[int]]] = {}
_SCHEDULE_DUB_CACHE: tuple[float, set[int]] | None = None

# Ensure MongoDB indexes
try:
    db.get_collection("dubbed_cache").create_index("language", unique=True)
    db.get_collection("dubbed_cache").create_index("expires_at", expireAfterSeconds=0)
except Exception as exc:
    logger.warning("Could not ensure index on dubbed_cache: %s", type(exc).__name__)


def normalize_dub_language(language: str | None) -> str:
    """Validate and normalize dub language key."""
    if not language:
        return "english"
    lang = str(language).strip().lower()
    if lang in SUPPORTED_DUB_LANGUAGES:
        return lang
    aliases = {
        "en": "english",
        "eng": "english",
        "es": "spanish",
        "esp": "spanish",
        "spa": "spanish",
        "de": "german",
        "deu": "german",
        "ger": "german",
        "fr": "french",
        "fra": "french",
        "fre": "french",
        "it": "italian",
        "ita": "italian",
        "pt": "portuguese",
        "por": "portuguese",
    }
    result = aliases.get(lang, "english")
    if result == "english" and lang not in ("english", "en", "eng"):
        logger.warning("Unknown dub language '%s', defaulting to english", language)
    return result


async def get_dubbed_mal_ids(language: str = "english", force_refresh: bool = False) -> set[int]:
    """
    Retrieve the set of MyAnimeList IDs that have an available dub in the given language.
    Checks in-memory cache first, then MongoDB, then fetches from MyDubList GitHub dataset.
    When force_refresh is True, bypasses cache to fetch fresh upstream data.
    """
    lang = normalize_dub_language(language)
    ids = await _get_mydublist_ids(lang, force_refresh)
    if lang == "english" and Config.ANIMESCHEDULE_TOKEN:
        ids = ids | await asyncio.to_thread(_schedule_dub_ids)
    return ids


def _schedule_dub_ids() -> set[int]:
    global _SCHEDULE_DUB_CACHE
    now = time.monotonic()
    cached = _SCHEDULE_DUB_CACHE
    if cached is not None and now - cached[0] < MEMORY_TTL_SECONDS:
        return cached[1]
    try:
        ids = set(db.animeschedule_dub_ids.distinct("mal_id"))
    except Exception as exc:
        logger.warning("Could not read AnimeSchedule dub IDs: %s", type(exc).__name__)
        return cached[1] if cached is not None else set()
    _SCHEDULE_DUB_CACHE = (now, ids)
    return ids


async def _get_mydublist_ids(lang: str, force_refresh: bool) -> set[int]:
    now_ts = time.time()

    # 1. In-memory check (skipped on force_refresh)
    if not force_refresh and lang in _MEMORY_DUB_CACHE:
        cached_ts, id_set = _MEMORY_DUB_CACHE[lang]
        if now_ts - cached_ts < MEMORY_TTL_SECONDS:
            return id_set

    col = db.get_collection("dubbed_cache")
    now_dt = datetime.now(UTC)

    # 2. MongoDB check (skipped on force_refresh)
    doc = None
    try:
        doc = col.find_one({"language": lang})
        if not force_refresh and doc and doc.get("mal_ids") and doc.get("expires_at"):
            # Ensure expires_at comparison is timezone-aware
            expires_at = doc["expires_at"]
            if expires_at.tzinfo is None:
                expires_at = expires_at.replace(tzinfo=UTC)
            if expires_at > now_dt:
                id_set = set(doc["mal_ids"])
                _MEMORY_DUB_CACHE[lang] = (now_ts, id_set)
                return id_set
    except Exception as exc:
        logger.warning("Error reading dubbed_cache for %s: %s", lang, type(exc).__name__)

    # 3. Fetch from MyDubList
    url = MYDUBLIST_URL_TEMPLATE.format(language=lang)
    try:
        resp = None
        try:
            client = get_client()
            resp = await client.get(url, timeout=12.0)
        except Exception:
            async with httpx.AsyncClient(timeout=12.0, follow_redirects=True) as direct_client:
                resp = await direct_client.get(url)

        if resp and resp.status_code == 200:
            data = resp.json()
            raw_ids = data.get("dubbed", [])
            mal_ids = [int(x) for x in raw_ids if str(x).isdigit()]
            id_set = set(mal_ids)

            col.update_one(
                {"language": lang},
                {
                    "$set": {
                        "language": lang,
                        "mal_ids": mal_ids,
                        "count": len(mal_ids),
                        "updated_at": now_dt,
                        "expires_at": now_dt + timedelta(days=DB_TTL_DAYS),
                    }
                },
                upsert=True,
            )
            _MEMORY_DUB_CACHE[lang] = (now_ts, id_set)
            logger.info("Fetched and cached %d %s dubbed anime from MyDubList", len(mal_ids), lang)
            return id_set
        else:
            logger.warning("MyDubList returned status %s for language %s", getattr(resp, "status_code", None), lang)
    except Exception as exc:
        logger.warning("Failed to fetch MyDubList for %s: %s", lang, type(exc).__name__)

    # 4. Fallback to existing stale MongoDB record if available
    if doc and doc.get("mal_ids"):
        logger.info("Using stale MongoDB dubbed cache for %s (%d items)", lang, len(doc["mal_ids"]))
        id_set = set(doc["mal_ids"])
        _MEMORY_DUB_CACHE[lang] = (now_ts, id_set)
        return id_set

    # 5. Fallback: empty set
    return set()


async def is_mal_id_dubbed(mal_id: int | str, language: str = "english") -> bool:
    """Check if a specific MAL ID has a dub in the specified language."""
    dubbed_ids = await get_dubbed_mal_ids(language)
    try:
        return int(mal_id) in dubbed_ids
    except (ValueError, TypeError):
        return False


async def dub_sync_loop():
    """Background loop to ensure dub database is loaded and refreshed every 24 hours across all supported languages."""
    while True:
        try:
            logger.info("Starting 24-hour background dub database sync for all supported languages...")
            for lang in SUPPORTED_DUB_LANGUAGES:
                try:
                    await get_dubbed_mal_ids(lang, force_refresh=True)
                    await asyncio.sleep(1.5)
                except Exception as lang_err:
                    logger.warning("Error refreshing dub cache for %s: %s", lang, lang_err)
            logger.info("24-hour background dub database sync completed.")
        except Exception as e:
            logger.warning("Error in background dub sync loop: %s", type(e).__name__)
        await asyncio.sleep(86400)


def trigger_dub_sync_background():
    """Start background task for periodic dub database sync."""
    try:
        asyncio.create_task(dub_sync_loop())
    except Exception as e:
        logger.warning("Could not launch background dub sync task: %s", type(e).__name__)


async def is_anime_dubbed(mal_id: int | str | None, language: str = "english") -> bool:
    """Check if a specific MyAnimeList ID is dubbed in the target language."""
    if not mal_id:
        return False
    try:
        mid = int(mal_id)
        dubbed_set = await get_dubbed_mal_ids(language)
        return mid in dubbed_set
    except (ValueError, TypeError):
        return False


def _extract_mal_id(meta: dict, kitsu_to_mal: dict[int, int], anilist_to_mal: dict[int, int]) -> int | None:
    """Extract MAL ID as an integer from a Stremio meta dictionary."""
    # 1. Direct mal_id / idMal field
    mid = meta.get("mal_id") or meta.get("idMal")
    if mid is not None and str(mid).isdigit():
        return int(mid)

    # 2. Meta ID prefix check (e.g. 'mal:123')
    stremio_id = str(meta.get("id", ""))
    if stremio_id.startswith("mal:"):
        part = stremio_id.split(":", 1)[1]
        if part.isdigit():
            return int(part)

    # 3. Kitsu / AniList ID resolution fallback from MongoDB id_cache
    if stremio_id.startswith("kitsu:"):
        k_id = stremio_id.split(":", 1)[1]
        if k_id.isascii() and k_id.isdigit() and len(k_id) <= 18:
            return kitsu_to_mal.get(int(k_id))
    elif stremio_id.startswith("anilist:"):
        a_id = stremio_id.split(":", 1)[1]
        if a_id.isascii() and a_id.isdigit() and len(a_id) <= 18:
            return anilist_to_mal.get(int(a_id))

    return None


async def filter_dubbed(metas: list, language: str = "english", key=None) -> list:
    """
    Filter a list of Stremio meta dictionaries to only keep titles
    that have a verified dub in the specified language.

    ``key`` maps each item to a meta-like dict ({"id", "mal_id"}) so raw
    tracker entries can be filtered before paging; the items themselves are kept.
    """
    if not metas:
        return []
    refs = [key(item) if key else item for item in metas]
    refs = [ref if isinstance(ref, dict) else {} for ref in refs]

    dubbed_ids = await get_dubbed_mal_ids(language)
    if not dubbed_ids:
        return []

    kitsu_ids = set()
    anilist_ids = set()
    for meta in refs:
        prefix, _, value = str(meta.get("id", "")).partition(":")
        if prefix in ("kitsu", "anilist") and value.isascii() and value.isdigit() and len(value) <= 18:
            if not str(meta.get("mal_id") or meta.get("idMal") or "").isdigit():
                (kitsu_ids if prefix == "kitsu" else anilist_ids).add(int(value))

    def load_mappings():
        kitsu_map, anilist_map = {}, {}
        collection = db.get_collection("id_cache")
        if kitsu_ids:
            for row in collection.find({"kitsu_id": {"$in": list(kitsu_ids)}}, {"kitsu_id": 1, "mal_id": 1}):
                if str(row.get("mal_id")).isdigit():
                    kitsu_map[row["kitsu_id"]] = int(row["mal_id"])
        if anilist_ids:
            # cache_ids stores anilist_id as a string; older rows may hold an int.
            wanted = [str(value) for value in anilist_ids] + list(anilist_ids)
            for row in collection.find({"anilist_id": {"$in": wanted}}, {"anilist_id": 1, "mal_id": 1}):
                key = str(row.get("anilist_id"))
                if key.isdigit() and str(row.get("mal_id")).isdigit():
                    anilist_map[int(key)] = int(row["mal_id"])
        # A cold id_cache (new user, new titles): fall back to the installed Fribb dataset.
        fribb = db.get_collection("fribb_mappings")
        for field, wanted, found in (("kitsu_id", kitsu_ids, kitsu_map), ("anilist_id", anilist_ids, anilist_map)):
            missing = [value for value in wanted if value not in found]
            if not missing:
                continue
            values = missing + [str(value) for value in missing]
            for row in fribb.find({field: {"$in": values}}, {field: 1, "mal_id": 1}):
                key = str(row.get(field))
                if key.isdigit() and str(row.get("mal_id")).isdigit():
                    found.setdefault(int(key), int(row["mal_id"]))
        return kitsu_map, anilist_map

    kitsu_to_mal, anilist_to_mal = await asyncio.to_thread(load_mappings) if (kitsu_ids or anilist_ids) else ({}, {})
    filtered = []
    for item, ref in zip(metas, refs):
        mid = _extract_mal_id(ref, kitsu_to_mal, anilist_to_mal)
        if mid is not None and mid in dubbed_ids:
            filtered.append(item)

    return filtered


filter_anime_list_by_dub = filter_dubbed

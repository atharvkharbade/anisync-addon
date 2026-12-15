import asyncio
import time
from typing import Any, Dict, List, Optional

import httpx

from app.lib.log import get_logger
from app.services.http import get_client
from config import Config

logger = get_logger("catalog")


class JikanRequestError(Exception):
    """Raised when every Jikan endpoint fails or errors and raise_on_error is set."""


JIKAN_PRIMARY_URL = getattr(Config, "JIKAN_PRIMARY_URL", "https://jikanfortheweebs.midnightignite.me/v4")
JIKAN_FALLBACK_URL = getattr(Config, "JIKAN_FALLBACK_URL", "https://api.jikan.moe/v4")

_jikan_semaphore: Optional[asyncio.Semaphore] = None

# A mirror that can't be reached (timeout, refused connection) is skipped for this long, so one
# dead mirror doesn't add a timeout to every request that falls through to it.
UNREACHABLE_COOLDOWN_SECONDS = 300
_unreachable_until: dict[str, float] = {}


def _reachable(endpoints: List[str]) -> List[str]:
    now = time.monotonic()
    live = [url for url in endpoints if _unreachable_until.get(url, 0) <= now]
    # All cooling down: try them anyway rather than fail without asking.
    return live or endpoints


def get_jikan_semaphore() -> asyncio.Semaphore:
    global _jikan_semaphore
    if _jikan_semaphore is None:
        custom_url = getattr(Config, "CUSTOM_JIKAN_URL", "").strip()
        limit = 15 if custom_url else 3
        _jikan_semaphore = asyncio.Semaphore(limit)
    return _jikan_semaphore


def get_jikan_endpoints() -> List[str]:
    """Build an ordered list of Jikan API endpoints.

    If CUSTOM_JIKAN_URL (or JIKAN_API_URL) env var is set, it becomes Primary (Tier 1).
    Followed by MidnightIgnite instance (Tier 2) and official Jikan API (Tier 3).
    """
    endpoints = []
    custom_url = getattr(Config, "CUSTOM_JIKAN_URL", "").strip()
    if custom_url:
        endpoints.append(custom_url)
    endpoints.append(JIKAN_PRIMARY_URL)
    endpoints.append(JIKAN_FALLBACK_URL)

    seen = set()
    unique_endpoints = []
    for ep in endpoints:
        cleaned = ep.rstrip("/")
        if cleaned and cleaned not in seen:
            seen.add(cleaned)
            unique_endpoints.append(cleaned)

    return unique_endpoints


async def _jikan_request(
    endpoint: str,
    params: Optional[Dict[str, Any]] = None,
    *,
    raise_on_error: bool = False,
) -> Optional[Dict[str, Any]]:
    """Execute a rate-limited request to Jikan API using ordered fallback endpoints."""
    clean_endpoint = endpoint.lstrip("/")
    endpoints = _reachable(get_jikan_endpoints())

    sem = get_jikan_semaphore()
    client = get_client()

    async with sem:
        for idx, base_url in enumerate(endpoints):
            full_url = f"{base_url}/{clean_endpoint}"
            try:
                resp = await client.get(full_url, params=params, timeout=3.5)
                if resp.status_code == 200:
                    data_json = resp.json()
                    # If endpoint returns valid data or is not a data-list response, return it
                    if data_json and (data_json.get("data") or "data" not in data_json):
                        items = data_json.get("data")
                        is_catalog_query = clean_endpoint.startswith("top") or clean_endpoint.startswith("seasons")
                        if isinstance(items, list) and is_catalog_query and len(items) < 15 and idx < len(endpoints) - 1:
                            logger.debug("Jikan endpoint %s returned sparse catalog data list (%s items), trying next fallback...", base_url, len(items))
                            continue
                        return data_json
                    elif idx < len(endpoints) - 1:
                        logger.debug("Jikan endpoint %s returned empty data list, trying next fallback...", base_url)
                        continue
                    return data_json
                elif resp.status_code == 404:
                    logger.debug("Jikan endpoint %s returned 404", base_url)
                    return None
                else:
                    logger.debug("Jikan endpoint %s returned status %s, trying next fallback...", base_url, resp.status_code)
            except Exception as e:
                if isinstance(e, (httpx.TimeoutException, httpx.NetworkError)):
                    _unreachable_until[base_url] = time.monotonic() + UNREACHABLE_COOLDOWN_SECONDS
                logger.debug("Jikan endpoint %s exception: %s, trying next fallback...", base_url, type(e).__name__)

    if raise_on_error:
        raise JikanRequestError(f"All Jikan endpoints failed for {clean_endpoint}")
    return None


async def get_anime_by_id(mal_id: int | str) -> Optional[Dict[str, Any]]:
    """Fetch anime metadata by MAL ID."""
    res = await _jikan_request(f"/anime/{mal_id}")
    return res.get("data") if res else None


async def get_anime_characters(mal_id: int | str, *, raise_on_error: bool = False) -> list[dict[str, Any]] | None:
    """Fetch character and voice actor credits for an anime by MAL ID."""
    res = await _jikan_request(f"/anime/{mal_id}/characters", raise_on_error=raise_on_error)
    return res.get("data") if res else None


async def get_person_full(person_id: int | str, *, raise_on_error: bool = False) -> dict[str, Any] | None:
    """Fetch full person profile and anime credits by MAL person ID."""
    res = await _jikan_request(f"/people/{person_id}/full", raise_on_error=raise_on_error)
    return res.get("data") if res else None


async def get_anime_episodes(mal_id: int | str, page: int = 1) -> Optional[List[Dict[str, Any]]]:
    """Fetch episode listing for anime by MAL ID."""
    res = await _jikan_request(f"/anime/{mal_id}/episodes", params={"page": page})
    return res.get("data") if res else None


async def get_anime_recommendations(mal_id: int | str) -> Optional[List[Dict[str, Any]]]:
    """Fetch community recommendations for anime by MAL ID."""
    res = await _jikan_request(f"/anime/{mal_id}/recommendations")
    return res.get("data") if res else None


async def get_season_now(page: int = 1) -> Optional[List[Dict[str, Any]]]:
    """Fetch current season airing anime list (/seasons/now)."""
    res = await _jikan_request("/seasons/now", params={"page": page})
    return res.get("data") if res else None


async def get_airing_schedule(filter_day: Optional[str] = None, page: int = 1) -> Optional[List[Dict[str, Any]]]:
    """Fetch broadcast schedule for a given day (e.g. filter_day='monday')."""
    params: Dict[str, Any] = {"page": page}
    if filter_day:
        params["filter"] = filter_day.lower()
    res = await _jikan_request("/schedules", params=params)
    return res.get("data") if res else None


async def get_top_anime(
    type_filter: Optional[str] = None, page: int = 1, filter_by: Optional[str] = None
) -> Optional[List[Dict[str, Any]]]:
    """Fetch top anime (e.g. type_filter='movie', 'tv'; filter_by='bypopularity', 'airing', 'favorite')."""
    params: Dict[str, Any] = {"page": page}
    if type_filter:
        params["type"] = type_filter.lower()
    if filter_by:
        params["filter"] = filter_by.lower()
    res = await _jikan_request("/top/anime", params=params)
    return res.get("data") if res else None

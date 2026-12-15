import asyncio
import json as _json
import urllib.request

from app.api.jikan import get_airing_schedule, get_season_now, get_top_anime
from app.lib.log import get_logger
from config import Config

logger = get_logger("catalog")


_KITSU_CATEGORY_QUERY = "&include=categories&fields%5Bcategories%5D=title"


def parse_kitsu_discovery_payload(payload: dict) -> list[dict]:
    """Attach resolved Kitsu category titles onto each anime item from JSON:API `included`."""
    if not isinstance(payload, dict):
        return []
    items = payload.get("data") or []
    cat_titles = {
        str(inc["id"]): title
        for inc in payload.get("included") or ()
        if isinstance(inc, dict)
        and inc.get("type") == "categories"
        and inc.get("id") is not None
        and isinstance((title := (inc.get("attributes") or {}).get("title")), str)
        and title
    }
    for item in items:
        if not isinstance(item, dict):
            continue
        rel_cats = ((item.get("relationships") or {}).get("categories") or {}).get("data") or ()
        item["_categories"] = [
            cat_titles[str(ref["id"])]
            for ref in rel_cats
            if isinstance(ref, dict) and ref.get("id") is not None and str(ref["id"]) in cat_titles
        ]
    return items


def _fetch_kitsu_sync(query_str: str) -> list:
    try:
        url = f"{Config.KITSU_API_BASE}/anime?{query_str}"
        req = urllib.request.Request(
            url,
            headers={
                "User-Agent": (
                    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                    "AppleWebKit/537.36 (KHTML, like Gecko) "
                    "Chrome/120.0.0.0 Safari/537.36"
                ),
                "Accept": "application/vnd.api+json",
            },
        )
        with urllib.request.urlopen(req, timeout=5) as resp:
            data = _json.loads(resp.read())
            return parse_kitsu_discovery_payload(data)
    except Exception as ex:
        logger.warning("Kitsu discovery fetch error (%s): %s", query_str, type(ex).__name__)
    return []


async def fetch_kitsu_discovery(query_str: str) -> list:
    return await asyncio.to_thread(_fetch_kitsu_sync, query_str)


def _safe_list(val) -> list:
    return val if isinstance(val, list) else []


async def fetch_supplemental_discovery_data() -> dict:
    """Fetches supplemental discovery data from Jikan and Kitsu concurrently."""
    try:
        jikan_pop_task = asyncio.create_task(get_top_anime(filter_by="bypopularity", page=1))
        jikan_airing_task = asyncio.create_task(get_top_anime(filter_by="airing", page=1))
        jikan_top_task = asyncio.create_task(get_top_anime(page=1))
        jikan_movie_task = asyncio.create_task(get_top_anime(type_filter="movie", page=1))
        jikan_season_task = asyncio.create_task(get_season_now(page=1))
        jikan_schedule_task = asyncio.create_task(get_airing_schedule(page=1))
        jikan_fav_task = asyncio.create_task(get_top_anime(filter_by="favorite", page=1))

        kitsu_pop_task = asyncio.create_task(
            fetch_kitsu_discovery(f"sort=-userCount&page%5Blimit%5D=20{_KITSU_CATEGORY_QUERY}")
        )
        kitsu_rating_task = asyncio.create_task(
            fetch_kitsu_discovery(f"sort=-averageRating&page%5Blimit%5D=20{_KITSU_CATEGORY_QUERY}")
        )
        kitsu_airing_task = asyncio.create_task(
            fetch_kitsu_discovery(f"filter%5Bstatus%5D=current&sort=-userCount&page%5Blimit%5D=20{_KITSU_CATEGORY_QUERY}")
        )
        kitsu_season_task = asyncio.create_task(
            fetch_kitsu_discovery(f"filter%5Bstatus%5D=current&sort=-createdAt&page%5Blimit%5D=20{_KITSU_CATEGORY_QUERY}")
        )
        kitsu_movie_task = asyncio.create_task(
            fetch_kitsu_discovery(f"filter%5Bsubtype%5D=movie&sort=-averageRating&page%5Blimit%5D=20{_KITSU_CATEGORY_QUERY}")
        )

        (
            jikan_pop,
            jikan_airing,
            jikan_top,
            jikan_movies,
            jikan_season_now,
            jikan_schedule,
            jikan_fav,
            kitsu_pop,
            kitsu_rating,
            kitsu_airing,
            kitsu_season,
            kitsu_movie,
        ) = await asyncio.gather(
            jikan_pop_task,
            jikan_airing_task,
            jikan_top_task,
            jikan_movie_task,
            jikan_season_task,
            jikan_schedule_task,
            jikan_fav_task,
            kitsu_pop_task,
            kitsu_rating_task,
            kitsu_airing_task,
            kitsu_season_task,
            kitsu_movie_task,
            return_exceptions=True,
        )
    except Exception as ex:
        logger.warning("Error fetching supplemental discovery data: %s", type(ex).__name__)
        jikan_pop = []
        jikan_airing = []
        jikan_top = []
        jikan_movies = []
        jikan_season_now = []
        jikan_schedule = []
        jikan_fav = []
        kitsu_pop = []
        kitsu_rating = []
        kitsu_airing = []
        kitsu_season = []
        kitsu_movie = []

    return {
        "jikan_pop": _safe_list(jikan_pop),
        "jikan_airing": _safe_list(jikan_airing),
        "jikan_top": _safe_list(jikan_top),
        "jikan_movies": _safe_list(jikan_movies),
        "jikan_season_now": _safe_list(jikan_season_now),
        "jikan_schedule": _safe_list(jikan_schedule),
        "jikan_fav": _safe_list(jikan_fav),
        "kitsu_pop": _safe_list(kitsu_pop),
        "kitsu_rating": _safe_list(kitsu_rating),
        "kitsu_airing": _safe_list(kitsu_airing),
        "kitsu_season": _safe_list(kitsu_season),
        "kitsu_movie": _safe_list(kitsu_movie),
    }

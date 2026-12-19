"""Jikan as a stand-in recommendation source while AniList can't answer.

Jikan's recommendation lists carry only an ID, a title and a vote count, which the strict filters
drop, so the top unseen titles also get their details. Everything is shaped like MAL API v2 nodes,
the format the MAL path already produces, so ranking and filtering need no new branch.
"""

import re
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import UTC, datetime, timedelta
from json import dumps

from app.api import jikan
from app.lib.log import get_logger
from app.services.db import get_cached_ids_by_mal_bulk
from app.services.recommendations.shared_cache import cached_seed_rows, discovery, get_features, save_seed_rows

logger = get_logger("recs")

JIKAN_DETAILS_PER_REBUILD = 10
JIKAN_SEARCH_PAGES_PER_REBUILD = 6
SEED_CACHE_DAYS = 1  # a stand-in; AniList's own rows are kept for 7 days

_STATUS = {
    "Finished Airing": "finished_airing",
    "Currently Airing": "currently_airing",
    "Not yet aired": "not_yet_aired",
}


def mapped_mal_ids(ids: list[int]) -> set[int]:
    """MAL IDs AniSync already maps to an AniList ID (no network)."""
    rows = get_cached_ids_by_mal_bulk([str(value) for value in ids]) if ids else {}
    return {int(mal_id) for mal_id, row in rows.items() if row.get("anilist_id") and not row.get("is_fallback")}


class JikanBudget:
    """Jikan calls left in one rebuild: show details, and search pages for theme/discovery fallbacks."""

    def __init__(self, details: int = JIKAN_DETAILS_PER_REBUILD, pages: int = JIKAN_SEARCH_PAGES_PER_REBUILD):
        self.details = details
        self.pages = pages

    def take_detail(self) -> bool:
        if self.details <= 0:
            return False
        self.details -= 1
        return True

    def take_page(self) -> bool:
        if self.pages <= 0:
            return False
        self.pages -= 1
        return True


def jikan_nsfw(rating: str | None) -> str | None:
    if not rating:
        return None
    if rating.startswith("Rx"):
        return "black"
    if rating.startswith("R+"):
        return "gray"
    return "white"


def _duration_seconds(value: str | None) -> int | None:
    if not value:
        return None
    hours = re.search(r"(\d+)\s*hr", value)
    minutes = re.search(r"(\d+)\s*min", value)
    total = (int(hours.group(1)) * 60 if hours else 0) + (int(minutes.group(1)) if minutes else 0)
    return total * 60 or None


def jikan_to_mal_node(anime: dict) -> dict:
    """A Jikan ``/anime`` entry in MAL API v2 node shape (genres include themes, as MAL's do)."""
    images = (anime.get("images") or {}).get("jpg") or {}
    names = [
        entry["name"]
        for field in ("genres", "explicit_genres", "themes", "demographics")
        for entry in anime.get(field) or ()
        if entry.get("name")
    ]
    season = anime.get("season")
    year = anime.get("year") or ((anime.get("aired") or {}).get("prop") or {}).get("from", {}).get("year")
    return {
        "id": anime.get("mal_id"),
        "title": anime.get("title") or "",
        "alternative_titles": {"en": anime.get("title_english") or "", "ja": anime.get("title_japanese") or ""},
        "main_picture": {"large": images.get("large_image_url"), "medium": images.get("image_url")},
        "genres": [{"name": name} for name in dict.fromkeys(names)],
        "start_season": {"year": year, "season": season} if year else None,
        "media_type": (anime.get("type") or "").lower().replace(" ", "_") or None,
        # Jikan's popularity is MAL's rank, like the MAL path's.
        "popularity": anime.get("popularity"),
        "mean": anime.get("score"),
        "synopsis": anime.get("synopsis") or "",
        "average_episode_duration": _duration_seconds(anime.get("duration")),
        "status": _STATUS.get(anime.get("status")),
        "num_episodes": anime.get("episodes"),
        "nsfw": jikan_nsfw(anime.get("rating")),
    }


async def jikan_seed_recommendations(mal_id: str, seen_mal: set[str], budget: JikanBudget) -> list[dict]:
    """MAL-shaped community recommendations for one seed, from Jikan.

    Titles AniSync can already map to AniList keep a bare node: hydration fills them from cached
    AniList features. Unmapped unseen titles get Jikan details while the budget lasts; the rest
    are left out, because the strict filters would drop them anyway.
    """
    key = f"jikan:{mal_id}"
    cached = cached_seed_rows([key])
    if key in cached:
        return cached[key]
    try:
        recs = await jikan.get_anime_recommendations(mal_id)
    except Exception as error:  # noqa: BLE001 - Jikan is best effort here
        logger.warning("Jikan recommendations unavailable: %s", type(error).__name__)
        return []
    if recs is None:
        return []
    ranked = sorted(
        (rec for rec in recs if (rec.get("entry") or {}).get("mal_id")),
        key=lambda rec: -(rec.get("votes") or 0),
    )
    mapped = mapped_mal_ids([int(rec["entry"]["mal_id"]) for rec in ranked])
    rows = []
    for rec in ranked:
        entry = rec["entry"]
        mid = int(entry["mal_id"])
        node = {"id": mid, "title": entry.get("title") or ""}
        if mid not in mapped:
            if str(mid) in seen_mal or not budget.take_detail():
                continue
            try:
                details = await jikan.get_anime_by_id(mid)
            except Exception:  # noqa: BLE001
                details = None
            if not details:
                continue
            node = jikan_to_mal_node(details)
        rows.append({"node": node, "num_recommendations": rec.get("votes") or 0})
    save_seed_rows({key: rows}, days=SEED_CACHE_DAYS)
    return rows


_rebuild_budget: ContextVar[JikanBudget | None] = ContextVar("recommendation_jikan_budget", default=None)


@contextmanager
def jikan_rebuild_budget():
    """One Jikan allowance for everything a rebuild asks of Jikan."""
    token = _rebuild_budget.set(JikanBudget())
    try:
        yield
    finally:
        _rebuild_budget.reset(token)


def current_budget() -> JikanBudget:
    budget = _rebuild_budget.get()
    if budget is None:
        # Outside a rebuild (tests, scripts): a fresh allowance per call.
        budget = JikanBudget()
    return budget


async def jikan_search_media(endpoint: str, params: dict, enough, *, max_pages: int = JIKAN_SEARCH_PAGES_PER_REBUILD) -> list[dict]:
    """AniList feature media for a Jikan search, for when AniList's own search fails.

    Jikan results are matched to cached AniList features by MAL ID, so relations and tag ranks are
    the real ones and theme/discovery filtering works unchanged; titles without cached features
    are left out. Pages are cached for a day.
    """
    budget = current_budget()
    media = []
    for page in range(1, max_pages + 1):
        key = "jikan:search:" + dumps((endpoint, sorted(params.items()), page), separators=(",", ":"))
        now = datetime.now(UTC)
        cached = discovery.find_one({"_id": key, "expires_at": {"$gt": now}})
        if cached is not None:
            items, has_next = cached["items"], bool(cached.get("has_next"))
        else:
            if not budget.take_page():
                break
            try:
                response = await jikan._jikan_request(endpoint, {**params, "page": page})
            except Exception as error:  # noqa: BLE001 - best effort
                logger.warning("Jikan search unavailable: %s", type(error).__name__)
                response = None
            if not response or not isinstance(response.get("data"), list):
                break
            mal_ids = [int(entry["mal_id"]) for entry in response["data"] if entry.get("mal_id")]
            # Cache only: this runs because AniList failed, so asking it again would just time out.
            found = await get_features(mal_ids, by_mal=True, max_batches=0)
            items = [found[mal_id] for mal_id in mal_ids if mal_id in found]
            has_next = bool((response.get("pagination") or {}).get("has_next_page"))
            discovery.update_one(
                {"_id": key},
                {"$set": {"items": items, "has_next": has_next, "expires_at": now + timedelta(days=1)}},
                upsert=True,
            )
        media.extend(items)
        if not has_next or enough(media):
            break
    return media


def jikan_search_params(names: list[str], *, hide_nsfw: bool, order_by: str) -> dict | None:
    """``/anime`` search parameters for AniList genre/tag names, or None if one has no MAL match."""
    from app.services.recommendations.mal_vocab import mal_id_for

    ids = [mal_id_for(name) for name in names]
    if not ids or None in ids:
        return None
    params = {"genres": ",".join(str(mal_id) for mal_id in ids), "order_by": order_by, "sort": "desc"}
    if hide_nsfw:
        # Only ever send sfw=true; an explicit false is read differently across Jikan builds.
        params["sfw"] = "true"
    return params

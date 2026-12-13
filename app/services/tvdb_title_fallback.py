"""Last-resort TVDB episode titles for entries that ani.zip and Kitsu leave blank.

A split cour (e.g. "Season 2 Part 2") shares one TVDB season with its earlier parts, so its
episode 1 is TVDB episode 13 when Part 1 had 12. The offset is only trusted when every
earlier part's episode count is known and the total fits the TVDB season exactly-or-under;
otherwise no plan is returned and episodes keep "Episode N".
"""

import asyncio

from app.lib.log import get_logger

logger = get_logger("meta")

_SERIES_SUBTYPES = {"tv", "ona"}


def _season_episode_count(tvdb_episodes: list[dict], season: int) -> int:
    count = 0
    for ep in tvdb_episodes or []:
        try:
            if int(ep.get("seasonNumber")) == season and int(ep.get("number")) > 0:
                count += 1
        except (TypeError, ValueError):
            continue
    return count


def plan_offset(own: dict, siblings: list[dict], season_count: int) -> int | None:
    """Offset into the TVDB season for ``own`` given its season siblings; None when unsafe.

    Each dict carries ``start`` (ISO date), ``episodes`` (int) and ``subtype``.
    """
    own_start, own_eps = own.get("start"), own.get("episodes")
    if not own_start or not isinstance(own_eps, int) or own_eps <= 0:
        return None
    offset = 0
    for sib in siblings:
        start, eps, subtype = sib.get("start"), sib.get("episodes"), (sib.get("subtype") or "").lower()
        if not start:
            return None
        if start >= own_start:
            continue
        if subtype not in _SERIES_SUBTYPES or not isinstance(eps, int) or eps <= 0:
            return None
        offset += eps
    if season_count <= 0 or offset + own_eps > season_count:
        return None
    return offset


async def build_tvdb_title_plan(kitsu_id, attributes: dict, tvdb_episodes: list[dict]) -> dict | None:
    """Return {"season", "offset"} for mapping Kitsu episode N to TVDB (season, offset + N), or None."""
    if not tvdb_episodes or not str(kitsu_id or "").isdigit():
        return None
    from app.routes.meta.fetchers import fetch_kitsu_meta
    from app.services.db import db

    col = db.get_collection("fribb_mappings")
    try:
        own_doc = await asyncio.to_thread(col.find_one, {"kitsu_id": int(kitsu_id)})
        season = (own_doc or {}).get("tvdb_season")
        tvdb_id = (own_doc or {}).get("tvdb_id")
        if not isinstance(season, int) or season <= 0 or not tvdb_id:
            return None
        sibling_docs = await asyncio.to_thread(
            lambda: list(col.find({"tvdb_id": tvdb_id, "tvdb_season": season, "kitsu_id": {"$ne": int(kitsu_id)}}))
        )
    except Exception as exc:
        logger.warning("TVDB title fallback mapping lookup failed for %s: %s", kitsu_id, type(exc).__name__)
        return None

    async def _sibling(doc: dict) -> dict:
        data = await fetch_kitsu_meta(str(doc.get("kitsu_id")), allow_nsfw=True)
        attrs = ((data or {}).get("data") or {}).get("attributes") or {}
        return {"start": attrs.get("startDate"), "episodes": attrs.get("episodeCount"), "subtype": attrs.get("subtype")}

    try:
        siblings = await asyncio.gather(*(_sibling(d) for d in sibling_docs if d.get("kitsu_id")))
    except Exception as exc:
        logger.warning("TVDB title fallback sibling lookup failed for %s: %s", kitsu_id, type(exc).__name__)
        return None

    own = {"start": attributes.get("startDate"), "episodes": attributes.get("episodeCount")}
    offset = plan_offset(own, list(siblings), _season_episode_count(tvdb_episodes, season))
    return None if offset is None else {"season": season, "offset": offset}

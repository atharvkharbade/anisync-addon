"""Fill catalog cards whose only Kitsu poster was a 15-minute signed link (dropped and flagged upstream)."""

from app.lib.anilist_covers import best_cover
from app.lib.log import get_logger

logger = get_logger("catalog")

_COVERS_QUERY = """
query ($ids: [Int]) {
  Page(page: 1, perPage: 50) {
    media(id_in: $ids, type: ANIME) { id coverImage { extraLarge large } bannerImage }
  }
}
"""


async def fill_missing_posters(metas: list[dict]) -> None:
    """Give poster-less Kitsu cards the AniList cover (and banner) via the Fribb kitsu→anilist mapping."""
    missing = [
        m for m in metas
        if m.get("_kitsu_art_expired") and not m.get("poster") and str(m.get("kitsu_id") or "").isdigit()
    ]
    if not missing:
        return
    try:
        import asyncio

        from app.api import anilist as anilist_api
        from app.services.db import db

        kitsu_ids = [int(m["kitsu_id"]) for m in missing][:50]
        docs = await asyncio.to_thread(
            lambda: list(db.get_collection("fribb_mappings").find(
                {"kitsu_id": {"$in": kitsu_ids}}, {"_id": 0, "kitsu_id": 1, "anilist_id": 1}
            ))
        )
        al_by_kitsu = {str(d["kitsu_id"]): str(d["anilist_id"]) for d in docs if str(d.get("anilist_id") or "").isdigit()}
        if not al_by_kitsu:
            return
        resp = await anilist_api._gql(None, _COVERS_QUERY, {"ids": [int(a) for a in set(al_by_kitsu.values())]})
        media = ((resp or {}).get("data") or {}).get("Page", {}).get("media") or []
        art = {str(m.get("id")): m for m in media if isinstance(m, dict)}
        for meta in missing:
            al_id = al_by_kitsu.get(str(meta["kitsu_id"]))
            found = art.get(al_id or "")
            if not found:
                continue
            meta["anilist_id"] = meta.get("anilist_id") or al_id
            meta["poster"] = best_cover(found.get("coverImage"))
            if not meta.get("background") and found.get("bannerImage"):
                meta["background"] = found["bannerImage"]
    except Exception as exc:
        logger.warning("AniList poster fill for Kitsu cards failed: %s", type(exc).__name__)

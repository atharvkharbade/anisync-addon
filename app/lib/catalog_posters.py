"""A few poster thumbnails per Discover catalog, for the configure page's catalog list.

Read from the prefetched discovery cache only, so rendering never waits on an API.
Adult titles are always left out: these are decorative previews, shown before the
user's own filter applies.
"""

from app.lib.catalog_defaults import DISCOVERY_CATALOG_IDS
from app.lib.log import get_logger
from app.services.db import db

logger = get_logger("catalog")

STRIP_SIZE = 4
_SCAN = 40


def discovery_poster_strips() -> dict[str, list[str]]:
    strips: dict[str, list[str]] = {}
    try:
        from app.routes.catalog.formatting import get_known_nsfw_kitsu_ids, is_nsfw_meta

        docs = {
            doc["catalog_id"]: doc.get("metas") or []
            for doc in db.get_collection("discovery_catalogs_cache").find(
                {"catalog_id": {"$in": list(DISCOVERY_CATALOG_IDS)}},
                {"catalog_id": 1, "metas": {"$slice": _SCAN}},
            )
        }
        used: set[str] = set()
        # Rows share many hits; prefer posters no earlier row showed, so each strip looks distinct.
        for catalog_id in DISCOVERY_CATALOG_IDS:
            metas = docs.get(catalog_id)
            if not metas:
                continue
            nsfw_ids = get_known_nsfw_kitsu_ids(metas)
            candidates = []
            for meta in metas:
                poster = meta.get("poster")
                kitsu_id = str(meta.get("kitsu_id") or "")
                if not isinstance(poster, str) or not poster.startswith("https://"):
                    continue
                if is_nsfw_meta(meta) or (kitsu_id and kitsu_id in nsfw_ids) or poster in candidates:
                    continue
                candidates.append(poster)
            fresh = [poster for poster in candidates if poster not in used]
            posters = (fresh + [poster for poster in candidates if poster in used])[:STRIP_SIZE]
            if posters:
                strips[catalog_id] = posters
                used.update(posters)
    except Exception as error:
        logger.warning("Could not read catalog posters: %s", type(error).__name__)
    return strips

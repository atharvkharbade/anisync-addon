"""What the configure page's catalog list shows for each row: Discover posters and rec row names.

Discover posters come from the prefetched discovery cache only, so rendering never waits
on an API. Adult titles are always left out: these are decorative previews, shown before
the user's own filter applies.
"""

from app.lib.catalog_defaults import DISCOVERY_CATALOG_IDS
from app.lib.log import get_logger
from app.lib.starter_lineups import CATALOG_EDITOR_ROWS
from app.services.db import db

logger = get_logger("catalog")

STRIP_SIZE = 4
_SCAN = 40


def discovery_poster_strips(discover_source: str = "blend") -> dict[str, list[str]]:
    strips: dict[str, list[str]] = {}
    source = (discover_source or "blend").strip().lower()
    if source not in ("blend", "anilist", "mal"):
        source = "blend"
    try:
        from app.routes.catalog.discovery.builder import SOURCE_SWITCHABLE_DISCOVERY_IDS
        from app.routes.catalog.formatting import get_known_nsfw_kitsu_ids, is_nsfw_meta

        col = db.get_collection("discovery_catalogs_cache")
        blend_docs = {
            doc["catalog_id"]: doc.get("metas") or []
            for doc in col.find(
                {"catalog_id": {"$in": list(DISCOVERY_CATALOG_IDS)}, "source": {"$exists": False}},
                {"catalog_id": 1, "metas": {"$slice": _SCAN}},
            )
        }
        source_docs = {}
        if source in ("anilist", "mal"):
            source_docs = {
                doc["catalog_id"]: doc.get("metas") or []
                for doc in col.find(
                    {"catalog_id": {"$in": list(SOURCE_SWITCHABLE_DISCOVERY_IDS)}, "source": source},
                    {"catalog_id": 1, "metas": {"$slice": _SCAN}},
                )
            }
        docs = {
            cid: (source_docs.get(cid) or blend_docs.get(cid) or [])
            for cid in DISCOVERY_CATALOG_IDS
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


# Shown until the first rebuild names a slot after one of the user's shows.
UNNAMED_SLOT = "Because you watched"


def recommendation_editor_rows(user: dict, *, include_inactive_themes: bool = False) -> tuple[bool, tuple]:
    """The editor's rows with rec rows as the user's app will show them.

    Users whose app re-reads row names get one row per slot, named after its show when it
    has one. Everyone else gets the single fixed-name row their app keeps.
    """
    from app.services.recommendations.slots import (
        LEGACY_LIKED_ID,
        LEGACY_LIKED_NAME,
        SLOT_IDS,
        live_row_names,
        slot_title,
    )
    from app.services.recommendations.themes import (
        LEGACY_THEME_ID,
        LEGACY_THEME_NAME,
        THEME_IDS,
        read_theme_map,
        theme_allowed,
        theme_count,
    )

    if user.get("is_guest"):
        return False, tuple(row for row in CATALOG_EDITOR_ROWS if row[0] not in THEME_IDS)
    live = live_row_names(user.get("uid"))
    labels = {}
    active_themes = THEME_IDS[:theme_count(user.get("rec_theme_rows"))] if live else ()
    if live:
        try:
            from app.services.recommendations.cache import recommendations_cache_collection

            cached = recommendations_cache_collection.find_one({"uid": str(user.get("uid"))}, {"slot_map": 1}) or {}
            language = (user.get("title_language") or "english").lower()
            for slot, row in (cached.get("slot_map") or {}).items():
                title = slot_title(row, language) if row.get("items") and not row.get("invalid") else ""
                if title and not (user.get("hide_nsfw", True) and row.get("is_adult")):
                    labels[slot] = f"Because you {row.get('verb') or 'watched'} {title}"
        except Exception as error:
            logger.warning("Could not read recommendation row names: %s", type(error).__name__)
        if active_themes:
            try:
                themes = read_theme_map(user.get("uid"))
                for catalog in active_themes:
                    row = themes.get(catalog) or {}
                    if row.get("title") and theme_allowed(row, user):
                        labels[catalog] = row["title"]
            except Exception as error:
                logger.warning("Could not read theme row names: %s", type(error).__name__)
    rows = []
    for item_id, name, source in CATALOG_EDITOR_ROWS:
        if item_id in SLOT_IDS:
            if live:
                rows.append((item_id, labels.get(item_id, UNNAMED_SLOT), source))
            elif item_id == SLOT_IDS[0]:
                rows.append((LEGACY_LIKED_ID, LEGACY_LIKED_NAME, source))
            continue
        if item_id in THEME_IDS:
            if live:
                if include_inactive_themes or item_id in active_themes:
                    rows.append((item_id, labels.get(item_id, name), source))
            elif item_id == THEME_IDS[0]:
                rows.append((LEGACY_THEME_ID, LEGACY_THEME_NAME, source))
            continue
        rows.append((item_id, labels.get(item_id, name), source))
    return live, tuple(rows)


def collapse_editor_slots(user: dict) -> dict:
    """Saved slot and theme choices, folded into the single fixed-name rows the editor shows."""
    from app.services.recommendations.slots import LEGACY_LIKED_ID, SLOT_IDS, collapse_slot_ids
    from app.services.recommendations.themes import LEGACY_THEME_ID, THEME_IDS, collapse_theme_ids, theme_count

    user = dict(user)
    configs = dict(user.get("catalog_configs") or {})
    if SLOT_IDS[0] in configs:
        configs[LEGACY_LIKED_ID] = configs[SLOT_IDS[0]]
    shown_themes = THEME_IDS[: theme_count(user.get("rec_theme_rows"))]
    first_theme = next((t for t in shown_themes if t in configs), THEME_IDS[0])
    if first_theme in configs:
        configs[LEGACY_THEME_ID] = configs[first_theme]
    user["catalog_configs"] = configs
    shown = SLOT_IDS[: user.get("rec_item_slots") or 2]
    if user.get("catalogs") is not None:
        user["catalogs"] = collapse_slot_ids([c for c in user["catalogs"] if c not in SLOT_IDS or c in shown])
        user["catalogs"] = collapse_theme_ids([c for c in user["catalogs"] if c not in THEME_IDS or c in shown_themes])
    if user.get("catalogs_order") is not None:
        user["catalogs_order"] = collapse_theme_ids(collapse_slot_ids(user["catalogs_order"]))
    return user

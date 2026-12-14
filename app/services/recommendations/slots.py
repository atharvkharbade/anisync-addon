"""Slot settings, manifest assignment, and the catalog's cached slot reader."""

from datetime import UTC, datetime, timedelta

from pymongo import ReturnDocument

from app.services.recommendations.cache import (
    DESCRIPTION_SCHEMA_VERSION,
    publish_recommendations,
    recommendations_cache_collection,
    sanitize_legacy_description,
)
from app.services.recommendations.history import ID_FIELDS
from app.services.recommendations.themes import LEGACY_THEME_ID, THEME_IDS

SLOT_IDS = ("anisync_item_1", "anisync_item_2", "anisync_item_3")
LEGACY_LIKED_ID = "anisync_liked"
STATIC_REC_IDS = ("anisync_rec", "anisync_loved")
REC_ROUTE_IDS = (*STATIC_REC_IDS, *SLOT_IDS, LEGACY_LIKED_ID, LEGACY_THEME_ID, *THEME_IDS)
LEGACY_LIKED_NAME = "More from your Watchlist"
# Named rows rotate about once a day. A little under 24 hours, so the daily rebuild's
# catalog push always lands on a row that is due for a new show.
SLOT_LIFETIME = timedelta(hours=20)
OBSOLETE_CACHE_FIELDS = (
    "item_items",
    "item_seed_title",
    "genre_1_items",
    "genre_1_name",
    "genre_2_items",
    "genre_2_name",
)
LEGACY_SETTING_MAPS = {
    "catalog_shapes": "shape",
    "catalog_placements": "placement",
    "catalog_shuffles": "shuffle",
    "catalog_poster_arts": "poster_art",
}


def slot_count(value) -> int:
    if isinstance(value, bool) or not isinstance(value, (str, int)):
        return 2
    try:
        return max(1, min(3, int(value)))
    except ValueError:
        return 2


def live_row_apps(uid) -> list[str]:
    """The linked apps that re-read AniSync's row names ("Stremio", "Nuvio"); see live_row_names."""
    if not uid:
        return []
    from app.services.db.install_links import STREMIO_ELIGIBLE
    from app.services.db.playback_grants import grants

    apps = []
    try:
        if grants("stremio").find_one({"_id": str(uid), **STREMIO_ELIGIBLE}, {"_id": 1}):
            apps.append("Stremio")
        if grants("nuvio").find_one({"_id": str(uid), "expired": {"$ne": True}}, {"_id": 1}):
            apps.append("Nuvio")
    except Exception:
        return apps
    return apps


def live_row_names(uid) -> bool:
    """Whether the user's app re-reads AniSync's row names after install.

    Stremio only learns new names when AniSync pushes them to a linked account; Nuvio
    re-reads the manifest URL on its own. Everyone else keeps the names from install day,
    so they get one row with a fixed name instead of rows named after a show.
    """
    if not uid:
        return False
    from app.services.db.install_links import STREMIO_ELIGIBLE
    from app.services.db.playback_grants import grants

    try:
        if grants("stremio").find_one({"_id": str(uid), **STREMIO_ELIGIBLE}, {"_id": 1}):
            return True
        return bool(grants("nuvio").find_one({"_id": str(uid), "expired": {"$ne": True}}, {"_id": 1}))
    except Exception:
        return False


def collapse_slot_ids(catalogs: list[str]) -> list[str]:
    """Show the slot rows as the single fixed-name row, where the first slot sat."""
    collapsed = []
    for catalog in catalogs:
        if catalog in SLOT_IDS or catalog == LEGACY_LIKED_ID:
            catalog = LEGACY_LIKED_ID
        if catalog not in collapsed:
            collapsed.append(catalog)
    return collapsed


def expand_slot_ids(catalogs: list[str], slots: tuple[str, ...]) -> list[str]:
    expanded = []
    seen = set()
    explicit_slots = set(catalogs).intersection(SLOT_IDS)
    for catalog in catalogs:
        if catalog == LEGACY_LIKED_ID:
            for slot in slots:
                if slot not in explicit_slots and slot not in seen:
                    expanded.append(slot)
                    seen.add(slot)
        elif catalog not in seen:
            expanded.append(catalog)
            seen.add(catalog)
    return expanded


def normalize_slot_settings(user: dict, *, for_configure: bool = False) -> dict:
    user = dict(user)
    user["rec_item_slots"] = slot_count(user.get("rec_item_slots"))
    active = SLOT_IDS if for_configure else SLOT_IDS[: user["rec_item_slots"]]
    if user.get("catalogs") is not None:
        user["catalogs"] = expand_slot_ids(user["catalogs"], active)
    if user.get("catalogs_order") is not None:
        user["catalogs_order"] = expand_slot_ids(user["catalogs_order"], SLOT_IDS)

    configs = dict(user.get("catalog_configs") or {})
    legacy = {}
    if not user.get("rec_slots_migrated"):
        for map_name, key in LEGACY_SETTING_MAPS.items():
            values = user.get(map_name) or {}
            if LEGACY_LIKED_ID in values:
                legacy[key] = values[LEGACY_LIKED_ID]
        sort = (user.get("catalog_sorts") or {}).get(LEGACY_LIKED_ID) or {}
        if sort.get("by"):
            legacy.update(sort_by=sort["by"], sort_order=sort.get("order", "desc"))
        legacy.update(configs.get(LEGACY_LIKED_ID) or {})
    for slot in SLOT_IDS:
        config = dict(legacy)
        for map_name, key in LEGACY_SETTING_MAPS.items():
            if slot in (values := user.get(map_name) or {}):
                config[key] = values[slot]
        sort = (user.get("catalog_sorts") or {}).get(slot) or {}
        if sort.get("by"):
            config.update(sort_by=sort["by"], sort_order=sort.get("order", "desc"))
        config.update(configs.get(slot) or {})
        config.pop("title", None)
        if config or slot in configs:
            configs[slot] = config
    user["catalog_configs"] = configs
    return user


def visible_slot_ids(user: dict) -> tuple[str, ...]:
    count = slot_count(user.get("rec_item_slots"))
    catalogs = user.get("catalogs")
    if catalogs is None:
        return SLOT_IDS[:count]
    expanded = expand_slot_ids(catalogs, SLOT_IDS[:count])
    return tuple(slot for slot in expanded if slot in SLOT_IDS[:count])


# A "Because you watched" row needs this many titles left after filters.
MIN_SLOT_ITEMS = 5


def identities(item: dict) -> set[tuple[str, str]]:
    return {(field, str(value)) for field in ID_FIELDS if (value := item.get(field) or item.get(f"seed_{field}"))}


def slot_title(row: dict, language: str) -> str:
    default = row.get("title") or ""
    titles = row.get("titles") or {}
    preferred = {"english": "english", "japanese": "native"}.get(language, "romaji")
    return titles.get(preferred) or default or titles.get("romaji") or titles.get("english") or ""


def _utc(value: datetime) -> datetime:
    return value if value.tzinfo else value.replace(tzinfo=UTC)


def choose_slot_map(user: dict, cache: dict, now: datetime) -> dict:
    previous = cache.get("slot_map") or {}
    slots = visible_slot_ids(user)
    chosen = dict(previous)
    incomplete = cache.get("history_complete") is False
    protected = []
    assignable = []
    # Set by "Refresh my rows" or a change to the settings rows are picked by: rows assigned
    # before it are due now rather than when their lifetime ends.
    requested = cache.get("rotate_requested_at")
    for slot in slots:
        row = previous.get(slot)
        unsafe = row and user.get("hide_nsfw", True) and row.get("is_adult")
        if row and not unsafe:
            assigned = _utc(row["assigned_at"])
            fresh = now - assigned < SLOT_LIFETIME and not (requested and assigned < _utc(requested))
            if incomplete or (not row.get("invalid") and fresh):
                protected.append(row)
                continue
        assignable.append(slot)
    used_ids = set().union(*(identities(row) for row in protected))
    used_franchises = {row.get("franchise") for row in protected if row.get("franchise")}
    # A rotation uses a different seed and leaves the slots pinned elsewhere alone.
    previously_used = set().union(*(identities(row) for row in previous.values()))
    previous_franchises = {
        row["franchise"] for row in previous.values() if row.get("franchise") and not row.get("invalid")
    }
    candidates = [
        row
        for row in cache.get("slot_candidates") or []
        if row.get("items") and (not user.get("hide_nsfw", True) or not row.get("is_adult"))
    ]
    for slot in assignable:
        row = previous.get(slot)
        available = next(
            (
                candidate
                for candidate in candidates
                if not (identities(candidate) & (used_ids | previously_used))
                and candidate.get("franchise") not in used_franchises | previous_franchises
            ),
            None,
        )
        if available is not None:
            chosen[slot] = {**available, "assigned_at": now}
        elif row and not row.get("invalid") and not (user.get("hide_nsfw", True) and row.get("is_adult")):
            chosen[slot] = row
        else:
            chosen.pop(slot, None)
        if current := chosen.get(slot):
            used_ids.update(identities(current))
            if current.get("franchise"):
                used_franchises.add(current["franchise"])
    return chosen


def read_or_assign_slots(user: dict) -> dict:
    uid = user.get("uid")
    if not uid or not visible_slot_ids(user):
        return {}
    selector = {"uid": str(uid)}
    fields = {
        "slot_map": 1, "slot_candidates": 1, "history_complete": 1, "map_revision": 1, "rebuild_revision": 1,
        "rotate_requested_at": 1,
    }
    current = recommendations_cache_collection.find_one(selector, fields)
    if not current:
        return {}
    chosen = choose_slot_map(user, current, datetime.now(UTC))
    if chosen == (current.get("slot_map") or {}):
        return chosen
    revision = {key: current.get(key, {"$exists": False}) for key in ("map_revision", "rebuild_revision")}
    change = {"$set": {"slot_map": chosen}, "$inc": {"map_revision": 1}}
    if chosen:
        change["$set"]["slots_ever_assigned"] = True
        change["$unset"] = {"liked_items": ""}
    published = recommendations_cache_collection.find_one_and_update(
        {**selector, **revision},
        change,
        projection={"slot_map": 1},
        return_document=ReturnDocument.AFTER,
    )
    if published is None:
        published = recommendations_cache_collection.find_one(selector, {"slot_map": 1}) or {}
    return published.get("slot_map") or {}


def union_slot_items(rows: list[list[dict]]) -> list[dict]:
    index = {}
    groups = {}
    for row in rows:
        for item in row:
            keys = identities(item) | {("id", item["id"])}
            matches = sorted({index[key] for key in keys if key in index})
            if not matches:
                position = len(index)
                groups[position] = (item, keys)
            else:
                position, *duplicates = matches
                _, aliases = groups[position]
                aliases.update(keys)
                for duplicate in duplicates:
                    aliases.update(groups.pop(duplicate)[1])
                keys = aliases
            index.update(dict.fromkeys(keys, position))
    return [item for item, _ in groups.values()]


def publish_slot_snapshot(
    uid: str,
    owner: str,
    fields: dict,
    history: dict,
    candidates: list[dict],
    assigned_rows: list[dict],
) -> dict | None:
    complete = getattr(history, "complete", True)
    current_history = list(history.values())
    # A manifest can change the map during a rebuild. Rebase on its committed assignment.
    for _ in range(3):
        current = recommendations_cache_collection.find_one({"uid": uid, "lease_owner": owner})
        if current is None:
            return None
        slot_map = {}
        for slot, row in (current.get("slot_map") or {}).items():
            updated = row
            if complete:
                keys = identities(row)
                show = next((entry for entry in current_history if identities(entry) & keys), None)
                replacement = next((entry for entry in [*assigned_rows, *candidates] if identities(entry) & keys), None)
                too_short = replacement is not None and len(replacement.get("items") or ()) < MIN_SLOT_ITEMS
                updated = {
                    **row, **(replacement or {}),
                    "invalid": show is None or show.get("status") == "dropped" or too_short,
                }
            slot_map[slot] = updated
        write = {
            **fields,
            "slot_map": slot_map,
            "history_complete": complete,
            "slot_candidates": [row for row in candidates if row["items"]],
            "rebuild_revision": (current.get("rebuild_revision") or 0) + 1,
        }
        if (
            "liked_items" in current
            and not current.get("slots_ever_assigned")
            and (current.get("schema_version") or 0) < DESCRIPTION_SCHEMA_VERSION
        ):
            write["liked_items"] = [sanitize_legacy_description(item) for item in current["liked_items"]]
        conditions = {"map_revision": current.get("map_revision", {"$exists": False})}
        removed = OBSOLETE_CACHE_FIELDS + (("liked_items",) if current.get("slots_ever_assigned") else ())
        if publish_recommendations(uid, owner, write, conditions=conditions, remove_fields=removed):
            return write
    return None

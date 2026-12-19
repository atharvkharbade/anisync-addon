"""Durable theme assignments and the shared visibility rules for their catalog IDs."""

from datetime import UTC, datetime

from app.services.db import db
from app.services.db.playback_grants import account_lock, exact_user, transfer_in_progress

THEME_IDS = ("anisync_theme_1", "anisync_theme_2", "anisync_theme_3")
LEGACY_THEME_ID = "anisync_theme"
LEGACY_THEME_NAME = "Theme Picks for You"
ADULT_THEME_GENRES = frozenset({"Ecchi", "Hentai"})
THEME_COLLECTION = "recommendation_themes"
DEFAULT_THEME_ROWS = 1
theme_collection = db.get_collection(THEME_COLLECTION)


def theme_count(value) -> int:
    if isinstance(value, bool):
        return 0
    if not isinstance(value, (str, int)):
        return DEFAULT_THEME_ROWS
    try:
        return max(0, min(len(THEME_IDS), int(value)))
    except ValueError:
        return DEFAULT_THEME_ROWS


def collapse_theme_ids(catalogs: list[str]) -> list[str]:
    """Show the theme rows as the single fixed-name row, where the first theme sat."""
    collapsed = []
    for catalog in catalogs:
        if catalog in THEME_IDS or catalog == LEGACY_THEME_ID:
            catalog = LEGACY_THEME_ID
        if catalog not in collapsed:
            collapsed.append(catalog)
    return collapsed


def expand_theme_ids(catalogs: list[str], themes: tuple[str, ...]) -> list[str]:
    expanded = []
    seen = set()
    explicit_themes = set(catalogs).intersection(THEME_IDS)
    for catalog in catalogs:
        if catalog == LEGACY_THEME_ID:
            for theme in themes:
                if theme not in explicit_themes and theme not in seen:
                    expanded.append(theme)
                    seen.add(theme)
        elif catalog not in seen:
            expanded.append(catalog)
            seen.add(catalog)
    return expanded


def normalize_theme_settings(user: dict, *, for_configure: bool = False) -> dict:
    user = dict(user)
    user["rec_theme_rows"] = theme_count(user.get("rec_theme_rows"))
    active = THEME_IDS if for_configure else THEME_IDS[: user["rec_theme_rows"]]
    if user.get("catalogs") is not None:
        user["catalogs"] = expand_theme_ids(user["catalogs"], active)
    if user.get("catalogs_order") is not None:
        user["catalogs_order"] = expand_theme_ids(user["catalogs_order"], THEME_IDS)

    configs = dict(user.get("catalog_configs") or {})
    legacy = dict(configs.get(LEGACY_THEME_ID) or {})
    for theme in THEME_IDS:
        config = dict(legacy)
        config.update(configs.get(theme) or {})
        config.pop("title", None)
        if config or theme in configs:
            configs[theme] = config
    user["catalog_configs"] = configs
    return user


def visible_theme_ids(user: dict) -> tuple[str, ...]:
    if user.get("is_guest") or not user.get("enable_recommendations"):
        return ()
    ids = THEME_IDS[: theme_count(user.get("rec_theme_rows"))]
    catalogs = user.get("catalogs")
    if catalogs is None:
        return ids
    expanded = expand_theme_ids(catalogs, ids)
    return tuple(catalog for catalog in ids if catalog in expanded)


def theme_allowed(row: dict, user: dict) -> bool:
    if user.get("hide_nsfw", True) and row.get("genre") in ADULT_THEME_GENRES:
        return False
    # A "Philosophy Comedy" row reads wrong once Comedy is hidden, even if a few items still pass.
    hidden_genres = {*(user.get("rec_excluded_series_genres") or ()), *(user.get("excluded_genres") or ())}
    if row.get("genre") in hidden_genres:
        return False
    hidden_tags = set(user.get("excluded_tags") or ())
    if row.get("tag") in hidden_tags:
        return False
    from app.routes.catalog.sorting.content_filters import _keyword_pattern

    keywords = _keyword_pattern(user)
    title = row.get("title")
    if keywords and isinstance(title, str) and keywords.search(title):
        return False
    return True


def read_theme_map(uid: str) -> dict:
    doc = theme_collection.find_one({"_id": str(uid)}) if uid else None
    return (doc or {}).get("rows") or {}


def prune_theme_map(uid: str, count: int) -> None:
    """Called while saving a lower count under the account lock."""
    if not count:
        theme_collection.delete_one({"_id": uid})
    else:
        theme_collection.update_one(
            {"_id": uid},
            {"$unset": dict.fromkeys((f"rows.{key}" for key in THEME_IDS[count:]), "")},
        )


def clear_theme_items(uid: str, database) -> None:
    database.get_collection(THEME_COLLECTION).update_one(
        {"_id": uid},
        {"$unset": dict.fromkeys((f"rows.{key}.items" for key in THEME_IDS), "")},
    )


def publish_theme_map(
    uid: str,
    owner: str,
    signature: str,
    previous: dict,
    refreshed: dict,
) -> bool:
    from app.services.recommendations.cache import recommendation_signature, recommendations_cache_collection

    # Deletion, transfer, playback invalidation and count changes also take this lock.
    with account_lock(uid):
        user = exact_user(uid)
        if (
            not user
            or not visible_theme_ids(user)
            or transfer_in_progress(uid)
            or recommendation_signature(user) != signature
            or not recommendations_cache_collection.find_one(
                {"uid": uid, "lease_owner": owner, "lease_until": {"$gt": datetime.now(UTC)}},
                {"_id": 1},
            )
            or read_theme_map(uid) != previous
        ):
            return False
        if refreshed != previous:
            theme_collection.update_one({"_id": uid}, {"$set": {"rows": refreshed}}, upsert=True)
        return True

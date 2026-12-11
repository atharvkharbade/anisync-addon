from copy import deepcopy

from app.lib.catalog_defaults import DISCOVERY_CATALOG_IDS
from app.services.db.kitsu_grants import KITSU_CATALOGS, get_kitsu_grant
from app.services.recommendations.slots import (
    LEGACY_LIKED_ID,
    LEGACY_LIKED_NAME,
    SLOT_IDS,
    STATIC_REC_IDS,
    collapse_slot_ids,
    live_row_names,
    normalize_slot_settings,
    read_or_assign_slots,
    slot_title,
    visible_slot_ids,
)
from app.services.recommendations.themes import (
    LEGACY_THEME_ID,
    LEGACY_THEME_NAME,
    THEME_IDS,
    collapse_theme_ids,
    normalize_theme_settings,
    read_theme_map,
    theme_allowed,
    visible_theme_ids,
)

CATALOGS = [
    {
        "type": "anime",
        "id": "anisync_search",
        "name": "Search",
        "extra": [{"name": "search", "isRequired": True}, {"name": "skip"}],
    },
    {
        "type": "anime",
        "id": "mal_watching",
        "name": "MAL: Watching",
        "extra": [{"name": "skip"}],
    },
    {
        "type": "anime",
        "id": "mal_plan_to_watch",
        "name": "MAL: Plan to Watch",
        "extra": [{"name": "skip"}],
    },
    {
        "type": "anime",
        "id": "mal_completed",
        "name": "MAL: Completed",
        "extra": [{"name": "skip"}],
    },
    {
        "type": "anime",
        "id": "mal_on_hold",
        "name": "MAL: On Hold",
        "extra": [{"name": "skip"}],
    },
    {
        "type": "anime",
        "id": "mal_dropped",
        "name": "MAL: Dropped",
        "extra": [{"name": "skip"}],
    },
    {
        "type": "anime",
        "id": "anilist_watching",
        "name": "AniList: Watching",
        "extra": [{"name": "skip"}],
    },
    {
        "type": "anime",
        "id": "anilist_planning",
        "name": "AniList: Planning",
        "extra": [{"name": "skip"}],
    },
    {
        "type": "anime",
        "id": "anilist_completed",
        "name": "AniList: Completed",
        "extra": [{"name": "skip"}],
    },
    {
        "type": "anime",
        "id": "anilist_paused",
        "name": "AniList: Paused",
        "extra": [{"name": "skip"}],
    },
    {
        "type": "anime",
        "id": "anilist_dropped",
        "name": "AniList: Dropped",
        "extra": [{"name": "skip"}],
    },
    {
        "type": "anime",
        "id": "anilist_repeating",
        "name": "AniList: Repeating",
        "extra": [{"name": "skip"}],
    },
    {
        "type": "anime",
        "id": "anilist_favourites",
        "name": "AniList: Favourites",
        "extra": [{"name": "skip"}],
    },
    {
        "type": "anime",
        "id": "simkl_watching",
        "name": "Simkl: Watching",
        "extra": [{"name": "skip"}],
    },
    {
        "type": "anime",
        "id": "simkl_plantowatch",
        "name": "Simkl: Plan to Watch",
        "extra": [{"name": "skip"}],
    },
    {
        "type": "anime",
        "id": "simkl_completed",
        "name": "Simkl: Completed",
        "extra": [{"name": "skip"}],
    },
    {
        "type": "anime",
        "id": "simkl_hold",
        "name": "Simkl: On Hold",
        "extra": [{"name": "skip"}],
    },
    {
        "type": "anime",
        "id": "simkl_dropped",
        "name": "Simkl: Dropped",
        "extra": [{"name": "skip"}],
    },
    *(
        {"type": "anime", "id": catalog_id, "name": f"Kitsu: {name}", "extra": [{"name": "skip"}]}
        for catalog_id, name in KITSU_CATALOGS.items()
    ),
    {
        "type": "anime",
        "id": "comb_watching",
        "name": "Watching",
        "extra": [{"name": "skip"}],
    },
    {
        "type": "anime",
        "id": "comb_plan_to_watch",
        "name": "Plan to Watch",
        "extra": [{"name": "skip"}],
    },
    {
        "type": "anime",
        "id": "comb_completed",
        "name": "Completed",
        "extra": [{"name": "skip"}],
    },
    {
        "type": "anime",
        "id": "comb_paused_on_hold",
        "name": "On Hold",
        "extra": [{"name": "skip"}],
    },
    {
        "type": "anime",
        "id": "comb_dropped",
        "name": "Dropped",
        "extra": [{"name": "skip"}],
    },
    {
        "type": "anime",
        "id": "anisync_rec",
        "name": "Top Picks for You",
        "extra": [{"name": "skip"}],
    },
    {
        "type": "anime",
        "id": "anisync_loved",
        "name": "Inspired by your Favorites",
        "extra": [{"name": "skip"}],
    },
    {
        "type": "anime",
        "id": LEGACY_LIKED_ID,
        "name": LEGACY_LIKED_NAME,
        "extra": [{"name": "skip"}],
    },
    *[
        {"type": "anime", "id": slot, "name": f"Recommendation Slot {index}", "extra": [{"name": "skip"}]}
        for index, slot in enumerate(SLOT_IDS, 1)
    ],
    {
        "type": "anime",
        "id": LEGACY_THEME_ID,
        "name": LEGACY_THEME_NAME,
        "extra": [{"name": "skip"}],
    },
    *(
        {"type": "anime", "id": theme, "name": f"Theme Row {index}", "extra": [{"name": "skip"}]}
        for index, theme in enumerate(THEME_IDS, 1)
    ),
    {
        "type": "anime",
        "id": "anisync_spotlight",
        "name": "Spotlight",
        "extra": [
            {
                "name": "genre",
                "options": ["Feature Films", "New Movies", "OVAs & Specials", "Classic Masterpieces"],
                "isRequired": False,
            },
            {"name": "skip"},
        ],
    },
    {
        "type": "anime",
        "id": "anisync_schedule",
        "name": "Weekly Release Calendar",
        "extra": [
            {
                "name": "genre",
                "options": ["Airing Today", "Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday"],
                "isRequired": False,
            },
            {"name": "skip"},
        ],
    },
    {
        "type": "anime",
        "id": "anisync_seasonal",
        "name": "Seasonal Showcase",
        "extra": [
            {
                "name": "genre",
                "options": ["Current Season", "Next Season", "Upcoming", "Winter", "Spring", "Summer", "Fall"],
                "isRequired": False,
            },
            {"name": "skip"},
        ],
    },
    {
        "type": "anime",
        "id": "anisync_trending",
        "name": "Trending",
        "extra": [{"name": "skip"}],
    },
    {
        "type": "anime",
        "id": "anisync_top_airing",
        "name": "Top Airing",
        "extra": [{"name": "skip"}],
    },
    {
        "type": "anime",
        "id": "anisync_highest_rated",
        "name": "Highest Rated",
        "extra": [{"name": "skip"}],
    },
    {
        "type": "anime",
        "id": "anisync_most_popular",
        "name": "Most Popular",
        "extra": [{"name": "skip"}],
    },
]

REC_CATALOG_IDS = (*STATIC_REC_IDS, LEGACY_LIKED_ID, *SLOT_IDS, LEGACY_THEME_ID, *THEME_IDS)

SHOW_PAGE_CATALOGS = [
    {
        "type": "anime",
        "id": "anisync_genre",
        "name": "Genre",
        "extra": [{"name": "genre", "isRequired": True}, {"name": "skip"}],
        "extraSupported": ["genre", "skip"],
        "extraRequired": ["genre"],
    },
    {
        "type": "anime",
        "id": "anisync_studio",
        "name": "Studio",
        "extra": [{"name": "studio", "isRequired": True}, {"name": "skip"}],
        "extraSupported": ["studio", "skip"],
        "extraRequired": ["studio"],
    },
    {
        "type": "anime",
        "id": "anisync_person",
        "name": "People",
        "extra": [{"name": "person", "isRequired": True}, {"name": "skip"}],
        "extraSupported": ["person", "skip"],
        "extraRequired": ["person"],
    },
    {
        "type": "series",
        "id": "anisync_similar",
        "name": "More Like This",
        "extra": [{"name": "similar", "isRequired": True}],
        "extraSupported": ["similar"],
        "extraRequired": ["similar"],
        "idPrefixes": ["kitsu:", "mal:", "anilist:"],
    },
    {
        "type": "movie",
        "id": "anisync_similar",
        "name": "More Like This",
        "extra": [{"name": "similar", "isRequired": True}],
        "extraSupported": ["similar"],
        "extraRequired": ["similar"],
        "idPrefixes": ["kitsu:", "mal:", "anilist:"],
    },
]
SHOW_PAGE_CATALOG_IDS = frozenset(cat["id"] for cat in SHOW_PAGE_CATALOGS)

def get_configured_catalog(cat: dict, catalog_configs: dict, catalog_shapes: dict, catalog_titles: dict, catalog_placements: dict) -> dict:
    c = cat.copy()
    cat_id = c.get("id")
    cat_cfg = catalog_configs.get(cat_id, {}) if isinstance(catalog_configs, dict) else {}
    shape = cat_cfg.get("shape") or catalog_shapes.get(cat_id, "poster")
    if shape == "landscape":
        c["posterShape"] = "landscape"
    else:
        c["posterShape"] = "poster"

    # Custom title override
    title = cat_cfg.get("title") or catalog_titles.get(cat_id)
    if cat_id not in (*SLOT_IDS, *THEME_IDS, LEGACY_LIKED_ID, LEGACY_THEME_ID) and title and str(title).strip():
        c["name"] = str(title).strip()

    # Placement: "discover_only" hides row from Home board while keeping in Discover (Nuvio & Stremio)
    placement = cat_cfg.get("placement") or catalog_placements.get(cat_id)

    # Deep-copy extra dicts to avoid mutating global CATALOGS
    extra_list = [dict(ex) for ex in c.get("extra", []) if isinstance(ex, dict) and "name" in ex]
    genre_ex = next((ex for ex in extra_list if ex.get("name") == "genre"), None)

    if placement == "discover_only":
        c["showInHome"] = False
        if cat_id != "anisync_search":
            if genre_ex:
                opts = list(genre_ex.get("options", []))
                if "None" not in opts:
                    opts.insert(0, "None")
                genre_ex["options"] = opts
                genre_ex["isRequired"] = True
            else:
                extra_list.insert(0, {"name": "genre", "isRequired": True, "options": ["None"]})
    else:
        c["showInHome"] = True
        if genre_ex:
            if genre_ex.get("options") == ["None"]:
                extra_list.remove(genre_ex)
            else:
                genre_ex["isRequired"] = False
                opts = list(genre_ex.get("options", []))
                if "None" in opts:
                    opts.remove("None")
                genre_ex["options"] = opts

    c["extra"] = extra_list
    # Standard Stremio protocol backward/forward compatibility (v3 + v4 & Nuvio)
    c["extraSupported"] = [ex["name"] for ex in extra_list if isinstance(ex, dict) and "name" in ex]
    c["extraRequired"] = [ex["name"] for ex in extra_list if isinstance(ex, dict) and ex.get("isRequired") is True]

    return c


_DEFAULT_OFF_EXTRA_LISTS = frozenset({"anilist_favourites", "kitsu_favourites"})


def _user_anilist_custom_catalogs(user: dict) -> list[dict]:
    snapshot_id = user.get("anilist_custom_lists_user_id")
    if snapshot_id and user.get("anilist_id") and str(user["anilist_id"]) != snapshot_id:
        return []
    items = []
    for entry in user.get("anilist_custom_lists") or []:
        if not isinstance(entry, dict):
            continue
        key = str(entry.get("key") or "").strip()
        name = str(entry.get("name") or "").strip()
        if not key or not name:
            continue
        items.append({
            "type": "anime",
            "id": f"anilist_custom_{key}",
            "name": f"AniList: {name}",
            "extra": [{"name": "skip"}],
        })
    return items


def _user_imported_catalogs(user: dict) -> list[dict]:
    if user.get("is_guest"):
        return []
    items = []
    for entry in user.get("custom_catalogs") or []:
        if not isinstance(entry, dict):
            continue
        cid = str(entry.get("id") or "").strip()
        name = str(entry.get("name") or "").strip()
        if not cid.startswith("anisync_custom_") or not name:
            continue
        items.append({
            "type": "anime",
            "id": cid,
            "name": name,
            "extra": [{"name": "skip"}],
        })
    return items


def filter_user_catalogs(user: dict) -> list[dict]:
    """Filter catalogs and apply shapes, custom titles, and placements based on active integrations and settings."""
    if user.get("is_guest"):
        enable_catalogs = False
        enable_recommendations = False
    else:
        enable_catalogs = user.get("enable_catalogs", True)
        enable_recommendations = user.get("enable_recommendations", False)

    enable_search = user.get("enable_search", True)
    enable_discovery_catalogs = user.get("enable_discovery_catalogs", True if user.get("is_guest") else False)

    show_links = user.get("show_page_links", True) is not False
    has_custom_catalogs = bool(not user.get("is_guest") and (user.get("custom_catalogs") or []))
    if not enable_catalogs and not enable_search and not enable_recommendations and not enable_discovery_catalogs and not has_custom_catalogs:
        return [deepcopy(cat) for cat in SHOW_PAGE_CATALOGS] if show_links else []

    mal_enabled = user.get("mal_access_token") and user.get("mal_enabled", True)
    anilist_enabled = user.get("anilist_token") and user.get("anilist_enabled", True)
    simkl_enabled = user.get("simkl_access_token") and user.get("simkl_enabled", True)
    kitsu_grant = get_kitsu_grant(user, {"token_expired": 1}) if enable_catalogs else None
    kitsu_enabled = bool(kitsu_grant and not kitsu_grant.get("token_expired") and user.get("kitsu_enabled", True))
    combine_enabled = user.get("combine_watchlists", False)
    slot_map = {}
    active_slots = ()
    live_names = False
    if enable_recommendations:
        user = normalize_slot_settings(user)
        user = normalize_theme_settings(user)
        active_slots = visible_slot_ids(user)
        slot_map = read_or_assign_slots(user)
        live_names = live_row_names(user.get("uid") or user.get("user_id"))
    active_themes = visible_theme_ids(user)
    theme_map = read_theme_map(user.get("uid") or user.get("user_id")) if active_themes and live_names else {}
    user_catalogs = user.get("catalogs")
    if user_catalogs is not None:
        user_catalogs = [c if c != "anime_tracker_search" else "anisync_search" for c in user_catalogs]
        if not live_names:
            # Only the slots this user shows feed the fixed-name row; hidden ones must not switch it on.
            user_catalogs = collapse_slot_ids([c for c in user_catalogs if c not in SLOT_IDS or c in active_slots])
            user_catalogs = collapse_theme_ids([c for c in user_catalogs if c not in THEME_IDS or c in active_themes])

    catalog_shapes = user.get("catalog_shapes", {}) or {}
    catalog_configs = user.get("catalog_configs", {}) or {}
    catalog_titles = user.get("catalog_titles", {}) or {}
    catalog_placements = user.get("catalog_placements", {}) or {}

    def _configure(cat):
        cat_id = cat["id"]
        if cat_id == LEGACY_THEME_ID:
            if live_names or not active_themes:
                return None
            # The fixed-name row stands in for the themes, so it wears the first active theme's row settings.
            configs = {**catalog_configs, cat_id: catalog_configs.get(active_themes[0]) or {}}
            return get_configured_catalog(cat, configs, catalog_shapes, catalog_titles, catalog_placements)
        if cat_id in THEME_IDS:
            if not live_names:
                return None
            row = theme_map.get(cat_id) or {}
            if cat_id not in active_themes or not row.get("title") or not row.get("items") or not theme_allowed(row, user):
                return None
            cat = {**cat, "name": row["title"]}
        if cat_id == LEGACY_LIKED_ID:
            if live_names or not active_slots:
                return None
            # The fixed-name row stands in for the slots, so it wears the first slot's row settings.
            configs = {**catalog_configs, cat_id: catalog_configs.get(active_slots[0]) or {}}
            return get_configured_catalog(cat, configs, catalog_shapes, catalog_titles, catalog_placements)
        if cat_id in SLOT_IDS:
            if not live_names:
                return None
            row = slot_map.get(cat_id) or {}
            if cat_id not in active_slots or not row.get("items") or row.get("invalid"):
                return None
            if user.get("hide_nsfw", True) and row.get("is_adult"):
                return None
            title = slot_title(row, (user.get("title_language") or "english").lower())
            if not title:
                return None
            cat = {**cat, "name": f"Because you {row['verb']} {title}"}
        return get_configured_catalog(cat, catalog_configs, catalog_shapes, catalog_titles, catalog_placements)

    active_catalogs = []
    imported_catalogs = _user_imported_catalogs(user)
    imported_ids = {c["id"] for c in imported_catalogs}
    all_catalogs = [*CATALOGS, *_user_anilist_custom_catalogs(user), *imported_catalogs]
    anilist_extra_ok = bool(anilist_enabled and not user.get("anilist_token_expired"))

    # 1. Add custom sorted catalogs first (if user has saved preferences)
    if user_catalogs is not None:
        for cat_id in user_catalogs:
            for cat in all_catalogs:
                if cat["id"] == cat_id:
                    # Apply visibility checks
                    if cat_id == "anisync_search":
                        if not enable_search:
                            continue
                    elif cat_id in REC_CATALOG_IDS:
                        if not enable_recommendations:
                            continue
                    elif cat_id in DISCOVERY_CATALOG_IDS:
                        if not enable_discovery_catalogs:
                            continue
                    elif cat_id in imported_ids:
                        pass
                    else:
                        if not enable_catalogs:
                            continue
                        if cat_id.startswith("mal_") and (combine_enabled or not mal_enabled):
                            continue
                        if (cat_id == "anilist_favourites" or cat_id.startswith("anilist_custom_")) and (
                            combine_enabled or not anilist_extra_ok
                        ):
                            continue
                        if cat_id.startswith("anilist_") and (combine_enabled or not anilist_enabled):
                            continue
                        if cat_id.startswith("simkl_") and (combine_enabled or not simkl_enabled):
                            continue
                        if cat_id in KITSU_CATALOGS and (combine_enabled or not kitsu_enabled):
                            continue
                        if cat_id.startswith("comb_") and (
                            not combine_enabled or not (mal_enabled or anilist_enabled or simkl_enabled or kitsu_enabled)
                        ):
                            continue

                    configured_cat = _configure(cat)
                    if configured_cat is not None and configured_cat not in active_catalogs:
                        active_catalogs.append(configured_cat)

        # 2. Append any other CATALOGS that were not explicitly in the sorted user_catalogs (e.g. search catalogs)
        for cat in all_catalogs:
            cat_id = cat["id"]
            if cat_id == "anisync_search":
                if not enable_search:
                    continue
            elif cat_id in REC_CATALOG_IDS:
                if not enable_recommendations:
                    continue
                if cat_id not in user_catalogs:
                    continue
            elif cat_id in DISCOVERY_CATALOG_IDS:
                if not enable_discovery_catalogs:
                    continue
                if cat_id not in user_catalogs:
                    continue
            elif cat_id in imported_ids:
                if cat_id not in user_catalogs:
                    continue
            else:
                if not enable_catalogs:
                    continue
                if cat_id.startswith("mal_") and (combine_enabled or not mal_enabled):
                    continue
                if (cat_id == "anilist_favourites" or cat_id.startswith("anilist_custom_")) and (
                    combine_enabled or not anilist_extra_ok
                ):
                    continue
                if cat_id.startswith("anilist_") and (combine_enabled or not anilist_enabled):
                    continue
                if cat_id.startswith("simkl_") and (combine_enabled or not simkl_enabled):
                    continue
                if cat_id in KITSU_CATALOGS and (combine_enabled or not kitsu_enabled):
                    continue
                if cat_id.startswith("comb_") and (
                    not combine_enabled or not (mal_enabled or anilist_enabled or simkl_enabled or kitsu_enabled)
                ):
                    continue
                # Omit if the user explicitly unchecked it
                if cat_id not in user_catalogs:
                    continue

            configured_cat = _configure(cat)
            if configured_cat is not None and configured_cat not in active_catalogs:
                active_catalogs.append(configured_cat)
    else:
        # Fallback to default catalog order if user has not customized them
        for cat in all_catalogs:
            cat_id = cat["id"]
            if cat_id in _DEFAULT_OFF_EXTRA_LISTS or cat_id.startswith("anilist_custom_"):
                continue
            if cat_id == "anisync_search":
                if not enable_search:
                    continue
            elif cat_id in REC_CATALOG_IDS:
                if not enable_recommendations:
                    continue
            elif cat_id in DISCOVERY_CATALOG_IDS:
                if not enable_discovery_catalogs:
                    continue
            elif cat_id in imported_ids:
                pass
            else:
                if not enable_catalogs:
                    continue
                if cat_id.startswith("mal_") and (combine_enabled or not mal_enabled):
                    continue
                if cat_id.startswith("anilist_") and (combine_enabled or not anilist_enabled):
                    continue
                if cat_id.startswith("simkl_") and (combine_enabled or not simkl_enabled):
                    continue
                if cat_id in KITSU_CATALOGS and (combine_enabled or not kitsu_enabled):
                    continue
                if cat_id.startswith("comb_") and (
                    not combine_enabled or not (mal_enabled or anilist_enabled or simkl_enabled or kitsu_enabled)
                ):
                    continue

            configured_cat = _configure(cat)
            if configured_cat is not None and configured_cat not in active_catalogs:
                active_catalogs.append(configured_cat)

    if show_links:
        active_catalogs.extend(deepcopy(cat) for cat in SHOW_PAGE_CATALOGS)

    return active_catalogs

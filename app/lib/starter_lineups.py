"""Catalog editor rows and the starting lineups built from them."""

from app.lib.simkl_credentials import simkl_version_for_token
from app.services.recommendations.slots import LEGACY_LIKED_ID, LEGACY_LIKED_NAME, SLOT_IDS, slot_count
from app.services.recommendations.themes import LEGACY_THEME_ID, LEGACY_THEME_NAME, THEME_IDS, theme_count

CATALOG_EDITOR_ROWS = (
    ('anisync_search', 'Search', 'search'),
    ('mal_watching', 'MAL: Watching', 'mal'),
    ('mal_plan_to_watch', 'MAL: Plan to Watch', 'mal'),
    ('mal_completed', 'MAL: Completed', 'mal'),
    ('mal_on_hold', 'MAL: On Hold', 'mal'),
    ('mal_dropped', 'MAL: Dropped', 'mal'),
    ('anilist_watching', 'AniList: Watching', 'anilist'),
    ('anilist_planning', 'AniList: Planning', 'anilist'),
    ('anilist_completed', 'AniList: Completed', 'anilist'),
    ('anilist_paused', 'AniList: Paused', 'anilist'),
    ('anilist_dropped', 'AniList: Dropped', 'anilist'),
    ('anilist_repeating', 'AniList: Repeating', 'anilist'),
    ('anilist_favourites', 'AniList: Favourites', 'anilist'),
    ('simkl_watching', 'Simkl: Watching', 'simkl'),
    ('simkl_plantowatch', 'Simkl: Plan to Watch', 'simkl'),
    ('simkl_completed', 'Simkl: Completed', 'simkl'),
    ('simkl_hold', 'Simkl: On Hold', 'simkl'),
    ('simkl_dropped', 'Simkl: Dropped', 'simkl'),
    ('kitsu_current', 'Kitsu: Watching', 'kitsu'),
    ('kitsu_planned', 'Kitsu: Plan to Watch', 'kitsu'),
    ('kitsu_completed', 'Kitsu: Completed', 'kitsu'),
    ('kitsu_on_hold', 'Kitsu: On Hold', 'kitsu'),
    ('kitsu_dropped', 'Kitsu: Dropped', 'kitsu'),
    ('kitsu_favourites', 'Kitsu: Favourites', 'kitsu'),
    ('comb_watching', 'Watching', 'combined'),
    ('comb_plan_to_watch', 'Plan to Watch', 'combined'),
    ('comb_completed', 'Completed', 'combined'),
    ('comb_paused_on_hold', 'On Hold', 'combined'),
    ('comb_dropped', 'Dropped', 'combined'),
    ('anisync_rec', 'Top Picks', 'rec'),
    ('anisync_loved', 'Inspired by your Favorites', 'rec'),
    ('anisync_item_1', 'Because you watched', 'rec'),
    ('anisync_item_2', 'Because you watched', 'rec'),
    ('anisync_item_3', 'Because you watched', 'rec'),
    *((catalog, "A theme picked for you", "rec") for catalog in THEME_IDS),
    ('anisync_spotlight', 'Spotlight', 'discovery'),
    ('anisync_schedule', 'Weekly Release Calendar', 'discovery'),
    ('anisync_seasonal', 'Seasonal Showcase', 'discovery'),
    ('anisync_trending', 'Trending', 'discovery'),
    ('anisync_top_airing', 'Top Airing', 'discovery'),
    ('anisync_highest_rated', 'Highest Rated', 'discovery'),
    ('anisync_most_popular', 'Most Popular', 'discovery'),
)

CATALOG_TITLE_LANGUAGES = (("english", "English"), ("romaji", "Romaji"), ("japanese", "Japanese"))

LINEUP_POSTERS = {
    "minimal": (
        "https://s4.anilist.co/file/anilistcdn/media/anime/cover/large/bx16498-buvcRTBx4NSm.jpg",
        "https://s4.anilist.co/file/anilistcdn/media/anime/cover/large/bx101922-WBsBl0ClmgYL.jpg",
        "https://s4.anilist.co/file/anilistcdn/media/anime/cover/large/bx113415-LHBAeoZDIsnF.jpg",
        "https://s4.anilist.co/file/anilistcdn/media/anime/cover/large/bx1535-kUgkcrfOrkUM.jpg",
        "https://s4.anilist.co/file/anilistcdn/media/anime/cover/large/bx21459-nYh85uj2Fuwr.jpg",
        "https://s4.anilist.co/file/anilistcdn/media/anime/cover/large/bx21087-B5DHjqZ3kW4b.jpg",
    ),
    "balanced": (
        "https://s4.anilist.co/file/anilistcdn/media/anime/cover/large/bx154587-qQTzQnEJJ3oB.jpg",
        "https://s4.anilist.co/file/anilistcdn/media/anime/cover/large/bx151807-it355ZgzquUd.png",
        "https://s4.anilist.co/file/anilistcdn/media/anime/cover/large/bx127230-DdP4vAdssLoz.png",
        "https://s4.anilist.co/file/anilistcdn/media/anime/cover/large/bx140960-Kb6R5nYQfjmP.jpg",
        "https://s4.anilist.co/file/anilistcdn/media/anime/cover/large/bx150672-WqmmwZ4nMzAy.png",
        "https://s4.anilist.co/file/anilistcdn/media/anime/cover/large/bx116674-p3zK4PUX2Aag.jpg",
    ),
    "everything": (
        "https://s4.anilist.co/file/anilistcdn/media/anime/cover/large/bx5114-nSWCgQlmOMtj.jpg",
        "https://s4.anilist.co/file/anilistcdn/media/anime/cover/large/bx9253-tIUXF2gfU8Sg.jpg",
        "https://s4.anilist.co/file/anilistcdn/media/anime/cover/large/bx11061-y5gsT1hoHuHw.png",
        "https://s4.anilist.co/file/anilistcdn/media/anime/cover/large/bx136430-gsBsJjA7hGh9.jpg",
        "https://s4.anilist.co/file/anilistcdn/media/anime/cover/large/bx114129-RLgSuh6YbeYx.jpg",
        "https://s4.anilist.co/file/anilistcdn/media/anime/cover/large/bx21-ELSYx3yMPcKM.jpg",
    ),
}

_WATCHING = {
    "mal_watching", "anilist_watching", "simkl_watching", "kitsu_current", "comb_watching",
}
_STARTER_LISTS = _WATCHING | {
    "mal_plan_to_watch", "mal_completed", "anilist_planning", "anilist_completed", "simkl_plantowatch",
    "simkl_completed", "kitsu_planned", "kitsu_completed", "comb_plan_to_watch", "comb_completed",
}
_TOKENS = {"mal": "mal_access_token", "anilist": "anilist_token", "simkl": "simkl_access_token"}
_GROUPS = {"rec": "Recommendations", "discovery": "Discover", "search": "Search"}


def has_catalog_editor(user, kitsu_connected):
    return bool(
        not user.get("is_guest") or kitsu_connected or any(user.get(token) for token in _TOKENS.values())
        or user.get("enable_recommendations", False)
        or user.get("enable_discovery_catalogs", bool(user.get("is_guest")))
        or user.get("enable_search", True)
    )


def build_starter_lineups(
    user, *, kitsu_connected, kitsu_expired, simkl_reconnect_needed=False, first_run=False, live_slots=True,
):
    active = [tracker for tracker, token in _TOKENS.items() if user.get(token) and user.get(f"{tracker}_enabled", True)]
    if kitsu_connected and not kitsu_expired and user.get("kitsu_enabled", True):
        active.append("kitsu")
    combined = user.get("combine_watchlists") and len(active) >= 2
    list_sources = {"combined"} if combined else set(active)

    configs = user.get("catalog_configs") or {}
    titles = user.get("catalog_titles") or {}
    placements = user.get("catalog_placements") or {}
    rows = {}
    generated_names = (*SLOT_IDS, *THEME_IDS)
    for catalog_id, label, source in CATALOG_EDITOR_ROWS:
        config = configs.get(catalog_id) or {}
        rows[catalog_id] = {
            "id": catalog_id,
            "label": (config.get("title") or titles.get(catalog_id) or label) if catalog_id not in generated_names else label,
            "group": _GROUPS.get(source, "Your lists"),
            "gate": {
                "rec": "enable_recommendations", "discovery": "enable_discovery_catalogs", "search": "enable_search",
            }.get(source, "enable_catalogs"),
            "home": source != "search" and (config.get("placement") or placements.get(catalog_id)) != "discover_only",
            "conditional": catalog_id in generated_names,
        }

    if live_slots:
        slot_ids = list(SLOT_IDS[:slot_count(user.get("rec_item_slots"))])
        slots = [slot_ids[0]]
        rows[slot_ids[0]] = {
            "id": slot_ids[0],
            "ids": slot_ids,
            "label": "Because You Watched",
            "group": _GROUPS["rec"],
            "gate": "enable_recommendations",
            "home": any(rows[slot]["home"] for slot in slot_ids),
            "conditional": False,
        }
    else:
        # Without a Stremio/Nuvio link the editor shows the slots as one fixed-name row.
        slots = [LEGACY_LIKED_ID]
        rows[LEGACY_LIKED_ID] = rows[SLOT_IDS[0]] | {
            "id": LEGACY_LIKED_ID, "label": LEGACY_LIKED_NAME, "conditional": False,
        }

    lists = [catalog_id for catalog_id, _, source in CATALOG_EDITOR_ROWS if source in list_sources]
    discovery = [catalog_id for catalog_id, _, source in CATALOG_EDITOR_ROWS if source == "discovery"]
    recs = [] if user.get("is_guest") else ["anisync_rec", "anisync_loved"]
    count = 2 if first_run and "rec_theme_rows" not in user else theme_count(user.get("rec_theme_rows"))
    if recs and count > 0:
        if live_slots:
            theme_ids = list(THEME_IDS[:count])
            themes = [theme_ids[0]]
            rows[theme_ids[0]] = {
                "id": theme_ids[0],
                "ids": theme_ids,
                "label": "Theme Picked for You",
                "group": _GROUPS["rec"],
                "gate": "enable_recommendations",
                "home": any(rows[theme]["home"] for theme in theme_ids),
                "conditional": False,
            }
        else:
            themes = [LEGACY_THEME_ID]
            rows[LEGACY_THEME_ID] = rows[THEME_IDS[0]] | {
                "id": LEGACY_THEME_ID, "label": LEGACY_THEME_NAME, "conditional": False,
            }
    else:
        themes = []
    search = ["anisync_search"]
    if not lists:
        # Guests and Stremio/Nuvio-only accounts: Discover rows carry the home screen.
        selected = (
            ("minimal", "Minimal", recs[:1] + ["anisync_trending", "anisync_seasonal"] + search),
            ("balanced", "Balanced", recs + themes + ["anisync_spotlight", "anisync_trending", "anisync_seasonal",
                                             "anisync_top_airing"] + search),
            ("everything", "Everything", recs + (slots if recs else [])
             + themes + discovery + search),
        )
    else:
        selected = None
    selected = selected or (
        ("minimal", "Minimal", [row for row in lists if row in _WATCHING] + recs[:1] + search),
        ("balanced", "Balanced", [row for row in lists if row in _STARTER_LISTS]
         + recs + themes + ["anisync_trending", "anisync_seasonal"] + search),
        ("everything", "Everything", lists + recs + slots
         + themes + discovery + search),
    )

    sync_trackers = []
    for tracker in active:
        if user.get(f"{tracker}_token_expired") or tracker == "kitsu" and not user.get("kitsu_link_id"):
            continue
        if tracker == "simkl":
            token = user["simkl_access_token"]
            v2 = user.get("simkl_token_version") == "v2" or simkl_version_for_token(token) == "v2"
            if simkl_reconnect_needed or (v2 and "media:write" not in (user.get("simkl_scope") or "").split()):
                continue
        sync_trackers.append(tracker)

    return {
        "lineups": [
            {
                "id": name, "label": label, "catalogs": len(ids),
                "home": sum(rows[row]["home"] for row in ids), "rows": [rows[row] for row in ids],
                "posters": list(LINEUP_POSTERS.get(name, ())),
            }
            for name, label, ids in selected
        ],
        "syncTrackers": sync_trackers,
        "themeRows": count if recs else 0,
    }

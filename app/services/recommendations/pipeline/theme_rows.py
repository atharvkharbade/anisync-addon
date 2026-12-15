"""Design and refresh catalog themes inside the recommendation rebuild."""

import re
from contextlib import nullcontext
from datetime import UTC, datetime
from json import dumps

import httpx
from pymongo.errors import PyMongoError

from app.api.anilist import AnilistRecommendationDeferred
from app.lib.id_resolver import bulk_resolve_to_kitsu
from app.lib.log import get_logger
from app.routes.catalog.sorting.content_filters import shown_in_catalogs
from app.services.recommendations.ai_enhancer import request_theme_design
from app.services.recommendations.filters import matches_filters
from app.services.recommendations.jikan_source import jikan_search_media, jikan_search_params
from app.services.recommendations.profile import (
    Vector,
    build_profile,
    item_weight,
    profile_score,
    sample_history,
    top_features,
)
from app.services.recommendations.shared_cache import (
    FEATURE_FIELDS,
    MAX_DISCOVERY_PAGES,
    continuation_pages,
    get_discovery_page,
    mark_degraded,
)
from app.services.recommendations.slots import identities
from app.services.recommendations.themes import ADULT_THEME_GENRES, THEME_IDS, theme_allowed, visible_theme_ids

from .candidates import anime_candidate, franchise_groups, prepared_items
from .slot_rows import PreparedSeeds
from .top_picks import bayesian_score

logger = get_logger("recs")
THEME_KINDS = dict(zip(THEME_IDS, ("core", "blend", "discovery"), strict=True))
MIN_THEME_ITEMS = 8
# AniList queries spent looking for a theme to replace a pinned row that no longer fills.
REPLACEMENT_TRIES = 3
FOLLOW_UPS = frozenset({"PREQUEL", "PARENT"})
MIN_TAG_RANK = 60
# A theme row shows up to this many titles; pages are read until it is full or AniList runs out.
THEME_ROW_SIZE = 30
# Titles to gather from Jikan before choosing, when AniList is down.
JIKAN_THEME_POOL = 100
THEME_SORT = ("SCORE_DESC", "POPULARITY_DESC")
THEME_GENRES = (
    frozenset(
        {
            "Action",
            "Adventure",
            "Comedy",
            "Drama",
            "Fantasy",
            "Horror",
            "Mahou Shoujo",
            "Mecha",
            "Music",
            "Mystery",
            "Psychological",
            "Romance",
            "Sci-Fi",
            "Slice of Life",
            "Sports",
            "Supernatural",
            "Thriller",
        }
    )
    | ADULT_THEME_GENRES
)
THEME_TAGS = frozenset(
    {
        "Aliens",
        "Alchemy",
        "Amnesia",
        "Animals",
        "Anthropomorphism",
        "Artificial Intelligence",
        "Assassins",
        "Band",
        "Baseball",
        "Basketball",
        "Board Game",
        "Body Swapping",
        "Camping",
        "Coming of Age",
        "Cosmic Horror",
        "Crime",
        "Cultivation",
        "Cyberpunk",
        "Dancing",
        "Delinquents",
        "Demons",
        "Detective",
        "Dinosaurs",
        "Dragons",
        "Drawing",
        "Dystopian",
        "Ensemble Cast",
        "Environmental",
        "Espionage",
        "Fairy Tale",
        "Family Life",
        "Fashion",
        "Fishing",
        "Food",
        "Found Family",
        "Ghost",
        "Gods",
        "Gourmet",
        "Historical",
        "Idol",
        "Isekai",
        "Iyashikei",
        "Kaiju",
        "Magic",
        "Martial Arts",
        "Medicine",
        "Military",
        "Mythology",
        "Ninja",
        "Office",
        "Outdoor Activities",
        "Parody",
        "Philosophy",
        "Pirates",
        "Post-Apocalyptic",
        "Reincarnation",
        "Revenge",
        "Robots",
        "Rural",
        "Samurai",
        "Satire",
        "School",
        "School Club",
        "Space",
        "Space Opera",
        "Steampunk",
        "Super Power",
        "Surreal Comedy",
        "Survival",
        "Swordplay",
        "Teacher",
        "Time Loop",
        "Time Manipulation",
        "Tokusatsu",
        "Travel",
        "Urban Fantasy",
        "Vampire",
        "Video Games",
        "Villainess",
        "Virtual World",
        "Volleyball",
        "War",
        "Witch",
        "Zombie",
    }
)
TAG_TITLES = {
    "Demons": "Demon",
    "Dragons": "Dragon",
    "Magic": "Magical",
    "Robots": "Robot",
    "Time Manipulation": "Time-Bending",
}
THEME_TITLE = re.compile(r"[A-Za-z0-9][A-Za-z0-9 &'-]{0,39}")
THEME_QUERY = f"""
    query ($genre: String, $tag: String, $rank: Int, $adult: Boolean, $sort: [MediaSort], $page: Int, $perPage: Int) {{
        Page(page: $page, perPage: $perPage) {{
            pageInfo {{ hasNextPage }}
            media(type: ANIME, genre: $genre, tag: $tag, minimumTagRank: $rank, isAdult: $adult, sort: $sort) {{
                {FEATURE_FIELDS}
            }}
        }}
    }}
"""


def _facets(profile: Vector, bucket: str, allowed: frozenset, limit: int) -> list[str]:
    return [key for key in top_features(profile, bucket, len(profile)) if key in allowed][:limit]


def _title(genre: str, tag: str) -> str:
    # "Urban Fantasy" already says Fantasy; "Urban Fantasy Fantasy" reads like a typo.
    if genre.casefold() in tag.casefold().split():
        return tag
    return f"{TAG_TITLES.get(tag, tag)} {genre}"


def _pair(row: dict) -> tuple[str, str]:
    return row["genre"], row["tag"]


def _auto_theme(kind: str, genres: list[str], tags: list[str], assigned: dict, tried: set) -> dict | None:
    used_genres = {row["genre"] for row in assigned.values()}
    used_tags = {row["tag"] for row in assigned.values()}
    ordered_genres = sorted(genres, key=used_genres.__contains__)
    ordered_tags = [tag for tag in tags if tag not in used_tags]
    if kind == "discovery":
        ordered_tags.sort(key=set(tags[:2]).__contains__)
    for genre in ordered_genres:
        for tag in ordered_tags:
            if (genre, tag) not in tried and genre != tag:
                return {"genre": genre, "tag": tag, "kind": kind, "title": _title(genre, tag), "source": "auto"}
    return None


def _title_words(value: str) -> str:
    return " ".join(re.findall(r"\w+", value.casefold()))


def _validate_ai(data: dict | None, genres: frozenset, history: list[dict], tags: frozenset = THEME_TAGS) -> dict[str, dict]:
    rows = data.get("themes") if isinstance(data, dict) else None
    if not isinstance(rows, list) or len(rows) > len(THEME_IDS):
        return {}
    genre_names = {genre.casefold(): genre for genre in genres}
    tag_names = {tag.casefold(): tag for tag in tags}
    show_titles = {
        f" {_title_words(title)} "
        for show in history
        for title in [show.get("title"), *(show.get("all_titles") or ())]
        if title and _title_words(title)
    }
    result = {}
    seen_kinds = set()
    seen_pairs = set()
    for row in rows:
        if not isinstance(row, dict):
            continue
        kind, genre, tag, title = (row.get(field) for field in ("kind", "genre", "tag", "title"))
        if not all(isinstance(value, str) for value in (kind, genre, tag, title)) or kind not in THEME_KINDS.values():
            continue
        if kind in seen_kinds:
            result.pop(kind, None)
            continue
        seen_kinds.add(kind)
        genre = genre_names.get(genre.strip().casefold())
        tag = tag_names.get(tag.strip().casefold())
        if not genre or not tag or genre == tag or (genre, tag) in seen_pairs:
            continue
        title = title.strip()
        words = f" {_title_words(title)} "
        if not THEME_TITLE.fullmatch(title) or any(show_title in words for show_title in show_titles):
            title = _title(genre, tag)
        result[kind] = {"genre": genre, "tag": tag, "kind": kind, "title": title, "source": "ai"}
        seen_pairs.add((genre, tag))
    return result


async def _ai_themes(
    user: dict, history: list[dict], features: dict, genres: frozenset, now: datetime, tags: frozenset = THEME_TAGS,
) -> dict:
    hide_nsfw = user.get("hide_nsfw", True)
    sample = sample_history([row for row in history if not row.get("playback_only")], now, hide_nsfw=hide_nsfw)
    if hide_nsfw:
        sample = [row for row in sample if not features.get(int(row.get("anilist_id") or 0), {}).get("isAdult")]
    if not sample:
        return {}
    profile = build_profile(sample, features, now, hide_nsfw=hide_nsfw)
    history_input = sorted(sample, key=lambda show: -item_weight(show, now))[:10]
    context = {
        "genres": {key: profile["genre", key] for key in _facets(profile, "genre", genres, 10)},
        "tags": {key: profile["tag", key] for key in _facets(profile, "tag", tags, 40)},
        "history": [{key: show.get(key) for key in ("title", "rating", "status")} for show in history_input],
        "allowed_genres": sorted(genres),
        "allowed_tags": sorted(tags),
    }
    prompt = (
        'Return {"themes": [{"title": "...", "genre": "...", "tag": "...", "kind": "core"}]}. '
        "Use one allowed genre and one allowed tag per theme. Provide one core, one blend, and one discovery theme. "
        "Use distinct pairs and English titles up to 40 characters with no show titles. Taste data follows.\n"
        + dumps(context, ensure_ascii=False)
    )
    return _validate_ai(await request_theme_design(user, prompt), genres, history, tags=tags)


def _item_keys(item: dict) -> set[tuple[str, str]]:
    return identities(item) | {("id", item["id"])}


def _unique_items(items: list[dict], taken: set) -> list[dict]:
    seen = set(taken)
    franchises = set()
    selected = []
    for item in items:
        keys = _item_keys(item)
        franchise = item.get("franchise")
        duplicate = bool(keys & seen)
        seen.update(keys)
        if duplicate or franchise in franchises:
            continue
        selected.append(item)
        if franchise is not None:
            franchises.add(franchise)
        if len(selected) == THEME_ROW_SIZE:
            break
    return selected


async def _fill_theme(
    row: dict,
    user: dict,
    watched: tuple,
    prepared: PreparedSeeds,
    used: set,
    other_rows: set,
    listed: set[int] = frozenset(),
) -> list[dict]:
    genre, tag = _pair(row)
    adult = False if user.get("hide_nsfw", True) else None
    key = "theme:v2:" + dumps((genre, tag, MIN_TAG_RANK, adult, THEME_SORT), separators=(",", ":"))
    variables = {"genre": genre, "tag": tag, "rank": MIN_TAG_RANK, "sort": list(THEME_SORT)}
    if adult is not None:
        # AniList reads an explicit null isAdult as a filter that matches nothing; leaving it out means "any".
        variables["adult"] = adult
    media = []
    selected = []
    # Heavy watchers have seen most of the top results, so keep reading until the row is full.
    for page in range(1, MAX_DISCOVERY_PAGES + 1):
        try:
            with continuation_pages() if page > 1 else nullcontext():
                batch, has_next = await get_discovery_page(key, THEME_QUERY, variables, ("Page",), "media", page)
        except (AnilistRecommendationDeferred, httpx.HTTPError):
            if media:
                # Pages are cached, so the next rebuild picks up from here.
                break
            params = jikan_search_params([genre, tag], hide_nsfw=adult is False, order_by="score")
            if params is None:
                raise
            # AniList can't answer: search Jikan for the same genre and theme instead.
            mark_degraded("themes")
            media = await jikan_search_media("/anime", params, lambda found: len(found) >= JIKAN_THEME_POOL)
            return await _select_theme_items(row, user, watched, prepared, used, other_rows, listed, media)
        media.extend(batch)
        selected = await _select_theme_items(row, user, watched, prepared, used, other_rows, listed, media)
        if len(selected) >= THEME_ROW_SIZE or not has_next:
            break
    return selected


async def _select_theme_items(
    row: dict,
    user: dict,
    watched: tuple,
    prepared: PreparedSeeds,
    used: set,
    other_rows: set,
    listed: set[int],
    page: list[dict],
) -> list[dict]:
    genre, tag = _pair(row)
    media = [
        entry
        for entry in page
        if genre in (entry.get("genres") or ())
        and any(
            feature.get("name") == tag
            and (feature.get("rank") or 0) >= MIN_TAG_RANK
            and not (feature.get("isGeneralSpoiler") or feature.get("isMediaSpoiler"))
            for feature in entry.get("tags") or ()
        )
        # A later season or a side movie makes no sense to someone who hasn't started the show.
        and not any(
            (edge or {}).get("relationType") in FOLLOW_UPS and ((edge or {}).get("node") or {}).get("type") == "ANIME"
            for edge in (entry.get("relations") or {}).get("edges") or ()
        )
    ]
    if not media:
        return []
    features = {**prepared.features, **{entry["id"]: entry for entry in media}}
    groups = franchise_groups(features)
    # Sequels and spin-offs of anything on the user's lists are not new recommendations.
    listed_franchises = {groups[aid] for aid in listed if aid in groups}
    media = [entry for entry in media if groups.get(entry["id"]) not in listed_franchises]
    if not media:
        return []
    kitsu = await bulk_resolve_to_kitsu(
        mal_ids=[str(entry["idMal"]) for entry in media if entry.get("idMal")],
        anilist_ids=[str(entry["id"]) for entry in media],
        skip_external=True,
    )
    candidates = []
    for entry in media:
        candidate = anime_candidate(entry, "theme")
        candidate["kitsu_id"] = kitsu.get(f"anilist:{entry['id']}") or kitsu.get(f"mal:{entry.get('idMal')}")
        candidates.append(candidate)
    today = datetime.now(UTC).date()
    eligible = [
        item
        for item in prepared_items(candidates, features, groups, user)
        if matches_filters(item, user, watched, strict_metadata=True) and shown_in_catalogs(item, user, today)
    ]

    def rank(item):
        entry = features[int(item["anilist_id"])]
        relevance = profile_score(prepared.profile, entry)
        quality = bayesian_score(entry)
        freshness = bool(_item_keys(item) & other_rows)
        if row["kind"] == "discovery":
            return freshness, -relevance, -quality, entry.get("popularity") or float("inf"), entry["id"]
        return freshness, -(relevance * quality), entry["id"]

    return _unique_items(sorted(eligible, key=rank), used)


async def _replacement(kind, genres, tags, assigned, catalog, tried, fill, user) -> tuple[dict, list] | None:
    others = {key: row for key, row in assigned.items() if key != catalog}
    tried = set(tried)
    for _ in range(REPLACEMENT_TRIES):
        candidate = _auto_theme(kind, genres, tags, others, tried)
        if not candidate:
            return None
        tried.add(_pair(candidate))
        if not theme_allowed(candidate, user):
            continue
        try:
            items = await fill(candidate)
        except (AnilistRecommendationDeferred, httpx.HTTPError, PyMongoError, ValueError):
            return None
        if len(items) >= MIN_THEME_ITEMS:
            return candidate, items
    return None


async def refresh_theme_rows(
    user: dict,
    previous: dict,
    history: dict,
    watched: tuple,
    prepared: PreparedSeeds,
    other_items: list[dict],
    *,
    rotate: bool = False,
) -> dict:
    """Refresh the theme rows' titles; with ``rotate``, also give each row a new theme.

    A rotated row avoids its current theme and prefers a genre the other rows don't use. If no
    new theme fills a row, it keeps its old theme rather than going empty.
    """
    active = visible_theme_ids(user)
    complete = getattr(history, "complete", True)
    now = datetime.now(UTC)
    genres = THEME_GENRES - ADULT_THEME_GENRES if user.get("hide_nsfw", True) else THEME_GENRES
    genres -= {*(user.get("rec_excluded_series_genres") or ()), *(user.get("excluded_genres") or ())}
    tags = THEME_TAGS - set(user.get("excluded_tags") or ())
    auto_genres = _facets(prepared.profile, "genre", genres, len(genres))
    auto_tags = _facets(prepared.profile, "tag", tags, len(tags))
    has_key = bool(user.get("gemini_api_key") or user.get("deepseek_api_key"))
    designing = complete and has_key and user.get("enable_ai_recommendations", True)
    ai = (
        await _ai_themes(user, list(history.values()), prepared.features, genres, now, tags)
        if (designing and (rotate or any(catalog not in previous for catalog in active)))
        else {}
    )
    updated = dict(previous)
    listed = (
        {aid for show in history.values() if (aid := int(show.get("anilist_id") or 0))}
        if user.get("recommendations_filter_watched", True)
        else set()
    )
    taken = set()
    other_rows = set().union(*(_item_keys(item) for item in other_items))
    reserved = {
        catalog: {key for item in previous[catalog].get("items") or () for key in _item_keys(item)}
        for catalog in active
        if catalog in previous
    }
    # Rows due a new theme; refreshed as new rows first, then as before if none fills.
    retiring = {catalog for catalog in active if catalog in previous} if rotate and complete else set()
    # Refresh published rows first. Each active ID gets one query and only new IDs get one retry.
    for catalog in sorted(active, key=lambda key: key not in previous or key in retiring):
        kind = THEME_KINDS[catalog]
        done = False
        for pinned in ([None, previous[catalog]] if catalog in retiring else [previous.get(catalog)]):
            if done:
                break
            tried = {_pair(row) for row in updated.values()}
            row = pinned or ai.get(kind)
            for _ in range(1 if pinned else 2):
                if not pinned:
                    if not complete:
                        break
                    while not row or _pair(row) in tried or not theme_allowed(row, user):
                        if row:
                            tried.add(_pair(row))
                        row = _auto_theme(kind, auto_genres, auto_tags, updated, tried)
                        if not row:
                            break
                    if not row:
                        break
                    tried.add(_pair(row))
                fresh = False
                # Leave later pins their old items in case their refresh fails.
                remaining = set().union(*(keys for key, keys in reserved.items() if key != catalog))
                try:
                    if not theme_allowed(row, user):
                        items = []
                        fresh = True
                    elif complete:
                        items = await _fill_theme(row, user, watched, prepared, taken | remaining, other_rows, listed)
                        fresh = True
                    else:
                        raise AnilistRecommendationDeferred("Incomplete recommendation history")
                except (AnilistRecommendationDeferred, httpx.HTTPError, PyMongoError, ValueError) as error:
                    if not pinned:
                        break
                    logger.debug("Theme refresh deferred: %s", type(error).__name__)
                    items = _unique_items(
                        [
                            item
                            for item in pinned.get("items") or ()
                            if matches_filters(item, user, watched, strict_metadata=True)
                        ],
                        taken,
                    )
                if pinned and fresh and complete and len(items) < MIN_THEME_ITEMS:
                    # Filters changed under a pinned row: swap in a theme that fills, else keep the pin.
                    swap = await _replacement(
                        kind, auto_genres, auto_tags, updated, catalog, tried | {_pair(pinned)},
                        lambda candidate: _fill_theme(
                            candidate, user, watched, prepared, taken | remaining, other_rows, listed
                        ),
                        user,
                    )
                    if swap:
                        pinned, (row, items) = None, swap
                if pinned or len(items) >= MIN_THEME_ITEMS:
                    assigned = pinned or {**row, "assigned_at": now}
                    updated[catalog] = {**assigned, "items": items}
                    taken.update(key for item in items for key in _item_keys(item))
                    done = True
                    break
                row = None
        reserved.pop(catalog, None)
    return updated

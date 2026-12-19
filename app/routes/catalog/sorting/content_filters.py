import re
from datetime import UTC, date, datetime

from app.services.tmdb import movie_release_dates, normalize_content_region

_UNRELEASED = frozenset({"not_yet_released", "upcoming", "unreleased", "tba", "not yet aired", "not_yet_aired"})
_RELEASED = frozenset({
    "releasing", "current", "hiatus", "finished", "cancelled", "currently airing", "finished airing",
    "currently_airing", "finished_airing",
})


def anilist_start_date(value: dict | None) -> str:
    value = value or {}
    year, month, day = (value.get(key) for key in ("year", "month", "day"))
    if not year:
        return ""
    if not month:
        return f"{year:04d}"
    if not day:
        return f"{year:04d}-{month:02d}"
    return f"{year:04d}-{month:02d}-{day:02d}"


def anilist_tags(values: list[dict] | None) -> list[str]:
    return [
        tag["name"] for tag in values or ()
        if isinstance(tag, dict) and tag.get("name") and (tag.get("rank") or 0) >= 50
    ]


def _title_strings(value):
    if isinstance(value, str):
        yield value
    elif isinstance(value, dict):
        for entry in value.values():
            yield from _title_strings(entry)
    elif isinstance(value, (list, tuple)):
        for entry in value:
            yield from _title_strings(entry)


def _matches_exclusions(meta, genres, tags, keywords):
    for field, excluded in (("genres", genres), ("tags", tags)):
        values = meta.get(field)
        if excluded and isinstance(values, (list, tuple, set)):
            if any(isinstance(value, str) and value in excluded for value in values):
                return True
    if not keywords:
        return False
    values = (meta.get("name"), meta.get("title_obj"), meta.get("description"))
    return any(keywords.search(value) for value in _title_strings(values))


def _keyword_pattern(user):
    parts = []
    for word in user.get("excluded_keywords") or ():
        if not word:
            continue
        escaped = re.escape(word)
        prefix = r"(?<!\w)" if re.match(r"\w", word[0]) else ""
        suffix = r"(?!\w)" if re.match(r"\w", word[-1]) else ""
        parts.append(f"{prefix}{escaped}{suffix}")
    return re.compile("|".join(parts), re.IGNORECASE) if parts else None


def excluded_by_user(meta: dict, user: dict) -> bool:
    """The genre, tag and word filters alone, for callers that pick rows before serving them."""
    genres = set(user.get("excluded_genres") or ())
    tags = set(user.get("excluded_tags") or ())
    keywords = _keyword_pattern(user)
    return bool(genres or tags or keywords) and _matches_exclusions(meta, genres, tags, keywords)


def shown_in_catalogs(meta: dict, user: dict, today: date) -> bool:
    """Best guess, before serving, at whether apply_content_filters keeps this catalog item.

    Movies are judged by AniList status here; serving also checks TMDB regional release dates.
    """
    if excluded_by_user(meta, user):
        return False
    kind = "movies" if meta.get("type") == "movie" else "series"
    return not (user.get(f"hide_unreleased_{kind}_catalogs") and is_unreleased(meta, today))


def is_unreleased(meta: dict, today: date) -> bool:
    status = str(meta.get("status") or "").strip().casefold()
    if status in _UNRELEASED:
        return True
    if status in _RELEASED:
        return False
    start = meta.get("start_date")
    if not isinstance(start, str) or len(start) != 10 or start[4] != "-" or start[7] != "-":
        return False
    try:
        return date.fromisoformat(start) > today
    except ValueError:
        return False


def _is_unclassified_kitsu_filler(meta: dict, genres: set[str], tags: set[str], *, context: str) -> bool:
    """Drop Kitsu-only catalog filler rows lacking genres and tags when the user excludes genres or tags."""
    if context == "search" or not (genres or tags):
        return False
    return (
        bool(meta.get("kitsu_id"))
        and not meta.get("anilist_id")
        and not meta.get("mal_id")
        and not meta.get("genres")
        and not meta.get("tags")
    )


async def apply_content_filters(metas, user, catalog_id, *, context, genre=None, pending=None):
    user = user or {}
    suffix = "search" if context == "search" else "catalogs"
    seasonal_exception = catalog_id == "anisync_seasonal" and (genre or "").casefold() in {"upcoming", "next season"}
    hide_series = user.get(f"hide_unreleased_series_{suffix}") and not seasonal_exception
    hide_movies = user.get(f"hide_unreleased_movies_{suffix}") and not seasonal_exception
    genres = set(user.get("excluded_genres") or ())
    tags = set(user.get("excluded_tags") or ())
    keywords = _keyword_pattern(user)
    if not (hide_series or hide_movies or genres or tags or keywords):
        return metas

    now = datetime.now(UTC)
    candidates = [
        meta
        for meta in metas
        if not _matches_exclusions(meta, genres, tags, keywords)
        and not _is_unclassified_kitsu_filler(meta, genres, tags, context=context)
    ]
    releases = {}
    if hide_movies:
        region = normalize_content_region(user.get("content_region"))
        releases, waiting = await movie_release_dates(candidates, region)
        if waiting and pending is not None:
            pending["tmdb"] = True

    visible = []
    for index, meta in enumerate(candidates):
        if meta.get("type") == "movie":
            release = releases.get(index)
            hide = hide_movies and (release > now if release else is_unreleased(meta, now.date()))
        else:
            hide = hide_series and is_unreleased(meta, now.date())
        if not hide:
            visible.append(meta)
    return visible

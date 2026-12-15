"""Shared eligibility rules for recommendations, discovery, and padding."""

from datetime import UTC, datetime

from app.services.recommendations.utils import is_proper_anime, normalize_title

AL_EXCLUDED_FORMATS = {"OVA", "SPECIAL", "MUSIC", "TV_SHORT", "TV_SPECIAL", "CM", "PV"}


def matches_filters(
    item: dict,
    user: dict,
    watched: tuple[set, set, set, set] | None = None,
    *,
    strict_metadata: bool = False,
) -> bool:
    if user.get("hide_nsfw", True) and (item.get("isAdult") or item.get("is_adult") or item.get("nsfw") is True):
        return False
    if user.get("hide_nsfw", True) and strict_metadata and item.get("adult_known") is False:
        return False
    if not item.get("name") or not is_proper_anime(item.get("name"), item.get("description")):
        return False
    if item.get("format") in AL_EXCLUDED_FORMATS or item.get("status") in {"NOT_YET_RELEASED", "not_yet_aired"}:
        return False
    duration = item.get("duration")
    if duration and duration <= 5:
        return False
    year = item.get("year")
    minimum = user.get("rec_year_min") or 1980
    maximum = user.get("rec_year_max") or datetime.now(UTC).year + 1
    if year and not minimum <= year <= maximum:
        return False
    if not year and strict_metadata:
        return False
    excluded = (
        user.get("rec_excluded_movie_genres" if item.get("type") == "movie" else "rec_excluded_series_genres") or []
    )
    genres = item.get("genres")
    if (excluded and strict_metadata and genres is None) or set(genres or ()).intersection(excluded):
        return False
    popularity = item.get("popularity") or 0
    score = item.get("score") or 0
    mal_popularity = item.get("popularity_source") == "mal"
    mainstream = popularity <= 1200 if mal_popularity and popularity else popularity >= 25000
    preference = user.get("rec_popularity", "balanced")
    if preference == "mainstream" and not mainstream:
        return False
    if preference == "gems" and (mainstream or score < 7.3 or (strict_metadata and not popularity)):
        return False
    if watched is not None and user.get("recommendations_filter_watched", True):
        for key, ids in zip(("mal_id", "anilist_id", "kitsu_id"), watched[:3], strict=True):
            if str(item.get(key)) in ids:
                return False
            if str(item.get("id") or "").removeprefix(key.removesuffix("_id") + ":") in ids:
                return False
        title = item.get("name") or ""
        if title.casefold() in watched[3] or normalize_title(title) in watched[3]:
            return False
    return True

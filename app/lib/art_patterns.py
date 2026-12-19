import re
from urllib.parse import quote, urlsplit

_ID_FIELDS = frozenset({"kitsu_id", "mal_id", "anilist_id", "simkl_id", "imdb_id", "tmdb_id", "tvdb_id"})
_EPISODE_FIELDS = frozenset({"episode", "absolute_episode", "entry_episode"})
_POSTER_FIELDS = frozenset({"shape", "endpoint", "id", "rpdb_key", "top_key"})
ART_PATTERN_FIELDS = {
    "custom_background_pattern": "Background",
    "custom_landscape_pattern": "Landscape",
    "custom_logo_pattern": "Logo",
    "custom_thumbnail_pattern": "Episode thumbnail",
}
_FIELD_LABELS = {**ART_PATTERN_FIELDS, "custom_poster_pattern": "Poster"}
_PLACEHOLDER = re.compile(r"\{([a-z_]+)\}")
_LATER_NUMBER = r"(?:[2-9]|[1-9]\d+)"
_SEQUEL = re.compile(
    rf"\b(?:(?:season|part|cour|act)\s+{_LATER_NUMBER}|{_LATER_NUMBER}(?:st|nd|rd|th)\s+season|arc|hen)\b"
    r"|\b(?:ii|iii|iv|vi|vii|viii|ix)$",
    re.I,
)


_POSTER_KEY = re.compile(r"^[A-Za-z0-9_-]{1,128}$")


def is_safe_poster_key(key: str | None) -> bool:
    """Return True when a poster provider API key contains only safe URL path characters."""
    return isinstance(key, str) and bool(_POSTER_KEY.fullmatch(key))


def validate_art_pattern(field: str, pattern: str) -> str:
    pattern = pattern.strip()
    if not pattern:
        return ""
    label = _FIELD_LABELS[field]
    if len(pattern) > 500:
        raise ValueError(f"{label} URL pattern must be 500 characters or fewer.")
    try:
        parsed = urlsplit(pattern)
        if (
            parsed.scheme != "https" or not parsed.hostname or parsed.port not in (None, 443)
            or parsed.username is not None or "{" in parsed.netloc or "}" in parsed.netloc
            or re.search(r"[\\\s\x00-\x1f\x7f]", pattern)
            or not re.fullmatch(r"[a-z0-9.-]+|[a-f0-9:.]+", parsed.hostname, re.I)
            or parsed.netloc.endswith(":")
        ):
            raise ValueError
    except ValueError:
        raise ValueError(f"{label} URL pattern must use HTTPS with a fixed host and no credentials or nonstandard port.") from None
    if field == "custom_poster_pattern":
        # The poster builder fills only these; {season} would be left in the URL.
        allowed = _ID_FIELDS | _POSTER_FIELDS
    else:
        allowed = _ID_FIELDS | {"season"}
        if field == "custom_thumbnail_pattern":
            allowed |= _EPISODE_FIELDS
    remaining = _PLACEHOLDER.sub("", pattern)
    if any(token not in allowed for token in _PLACEHOLDER.findall(pattern)) or "{" in remaining or "}" in remaining:
        raise ValueError(f"{label} URL pattern contains an unsupported placeholder.")
    return pattern


def fill_art_pattern(pattern: str | None, values: dict) -> str | None:
    if not pattern:
        return None

    def substitute(match: re.Match) -> str:
        value = values.get(match[1])
        if value is None or value == "":
            raise KeyError(match[1])
        return quote(str(value), safe="")

    try:
        return _PLACEHOLDER.sub(substitute, pattern)
    except KeyError:
        return None


def tmdb_from_mapping(mapping: dict, *, is_movie: bool) -> str | None:
    kind = "movie" if is_movie else "tv"
    generic_id = mapping.get("tmdb_id")
    if isinstance(generic_id, dict):
        generic_id = generic_id.get(kind)
    value = mapping.get(f"tmdb_{kind}_id") or generic_id
    return str(value) if value else None


def entry_art_season(
    mapped_season: int | None, title: str, *, is_movie: bool = False, likely_sequel: bool = False,
) -> int | None:
    if is_movie:
        return None
    if mapped_season is not None:
        return mapped_season if type(mapped_season) is int and mapped_season > 0 else None
    return None if likely_sequel or _SEQUEL.search(title) else 1

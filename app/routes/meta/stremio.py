import asyncio
import html
import re
import urllib.parse
from datetime import UTC, date, datetime

from app.lib.anilist_covers import stable_image
from app.lib.anilist_vocab import ANILIST_GENRE_SET
from app.lib.art_patterns import entry_art_season, fill_art_pattern
from app.lib.episode_release import ReleaseDate, schedule_overrides
from app.lib.languages import get_anizp_language_key, normalize_metadata_language
from app.lib.meta_providers import pick_backdrop
from app.services.episode_skip import SkipOptions, is_hidden
from app.services.show_details import normalize_cast_source, valid_youtube_id

from .fetchers import clean_imdb_id

# Roman numerals used as sequel markers. Single letters (i, v, x) are omitted on purpose:
# they collide with ordinary title words such as "SPY x FAMILY" or "Hunter x Hunter".
_ROMAN_SEASONS = {"ii": 2, "iii": 3, "iv": 4, "vi": 6, "vii": 7, "viii": 8, "ix": 9}

# Max distance between the anime premiere and a Cinemeta season's Episode 1 air date
# (absorbs JP vs US release-day differences and simulcast delays).
_SEASON_PREMIERE_TOLERANCE_DAYS = 60


_RE_YEAR = re.compile(r"^(\d{4})$")
_RE_YEAR_MONTH = re.compile(r"^(\d{4})[-/](\d{1,2})$")
_RE_YMD = re.compile(r"^(\d{4})[-/](\d{1,2})[-/](\d{1,2})$")
_RE_ISO_MS_Z = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}\.\d+Z$")
_RE_IMDB_ID = re.compile(r"^tt\d{5,12}$")


def _normalize_iso_released(val) -> str | None:
    """Normalize a date/timestamp string into strict ISO-8601 UTC format for Stremio."""
    if not val or not isinstance(val, str):
        return None
    s = val.strip()
    if not s:
        return None
    if _RE_ISO_MS_Z.match(s):
        try:
            datetime.fromisoformat(s[:-1] + "+00:00")
            return s
        except ValueError:
            return None
    if m := _RE_YEAR.match(s):
        year = int(m.group(1))
        return f"{year:04d}-01-01T00:00:00Z" if 1 <= year <= 9999 else None
    if m := _RE_YEAR_MONTH.match(s):
        try:
            return datetime(int(m.group(1)), int(m.group(2)), 1).strftime("%Y-%m-%dT00:00:00Z")
        except ValueError:
            return None
    if m := _RE_YMD.match(s):
        try:
            return datetime(int(m.group(1)), int(m.group(2)), int(m.group(3))).strftime("%Y-%m-%dT00:00:00Z")
        except ValueError:
            return None
    normalized = re.sub(r"^(\d{4})/(\d{2})/(\d{2})(?=[T\s])", r"\1-\2-\3", s)
    try:
        dt = datetime.fromisoformat(normalized)
    except ValueError:
        return None
    if dt.tzinfo is not None:
        dt = dt.astimezone(UTC)
    return dt.strftime("%Y-%m-%dT%H:%M:%SZ")


def _episode_release_date(fallback: str | None, air_date_utc: str | None) -> ReleaseDate | None:
    normalized = _normalize_iso_released(fallback)
    try:
        baseline = datetime.fromisoformat(normalized) if normalized else None
    except ValueError:
        baseline = None
    if isinstance(air_date_utc, str) and "T" in air_date_utc:
        try:
            exact = datetime.fromisoformat(air_date_utc)
            if exact.tzinfo and exact.year > 1:
                exact = exact.astimezone(UTC)
                if baseline is None or abs((exact.date() - baseline.date()).days) <= 1:
                    return ReleaseDate(exact, original=_normalize_iso_released(air_date_utc))
        except (ValueError, OverflowError):
            pass
    return ReleaseDate(baseline, False, normalized) if baseline else None


def _parse_date(value) -> date | None:
    if not value or not isinstance(value, str):
        return None
    try:
        return datetime.strptime(value.strip()[:10].replace("/", "-"), "%Y-%m-%d").date()
    except ValueError:
        return None


def _title_season_candidates(titles: list[str]) -> list[int]:
    """Season numbers suggested by titles. "Part N" / "Cour N" are split cours of one season, not seasons."""
    found = []
    for t in titles:
        if not t:
            continue
        for pattern in (
            r"\bseason\s*(\d+)\b",
            r"\b(\d+)(?:st|nd|rd|th)\s+season\b",
            r"(?:\s|^|\()(\d+)\s*(?:\)|$)",  # trailing number, e.g. "Bungou Stray Dogs 5"
        ):
            m = re.search(pattern, t, re.IGNORECASE)
            if m and 1 <= int(m.group(1)) < 50:  # exclude release years like (2011)
                found.append(int(m.group(1)))
        for word in re.sub(r"[^\w\s]", " ", t.lower()).split():
            if word in _ROMAN_SEASONS:
                found.append(_ROMAN_SEASONS[word])
    return list(dict.fromkeys(found))


def detect_anime_season(
    canonical_title: str,
    titles_dict: dict | None,
    anizp_episodes: dict | None,
    cinemeta_videos: list | None,
    start_date_str: str | None,
) -> int | None:
    """
    Deterministically detects which season number an anime corresponds to in multi-season
    databases (Cinemeta / TheTVDB / IMDb).

    1. Checks AniZip episode metadata for any non-null seasonNumber.
    2. When Cinemeta has per-season Episode 1 air dates, a season is only accepted if its
       premiere lies within _SEASON_PREMIERE_TOLERANCE_DAYS of the anime's start date:
       first among the season numbers suggested by the titles, then the nearest premiere.
       Titles alone are not trusted here ("Kaiju No. 8" is not season 8, and "Part 2"
       is usually the second cour of a season).
    3. Without usable Cinemeta dates, falls back to the first title-suggested season.
    """
    # 1. From AniZip episode metadata
    if anizp_episodes and isinstance(anizp_episodes, dict):
        for ep in anizp_episodes.values():
            if isinstance(ep, dict) and ep.get("seasonNumber") is not None:
                try:
                    s_val = int(ep["seasonNumber"])
                    if s_val > 0:
                        return s_val
                except (ValueError, TypeError):
                    pass

    all_titles = [canonical_title]
    if titles_dict and isinstance(titles_dict, dict):
        all_titles.extend(str(v) for v in titles_dict.values() if v)
    title_seasons = _title_season_candidates(all_titles)

    # Episode 1 air date of each Cinemeta season
    season_starts = {}
    for v in cinemeta_videos or []:
        if not isinstance(v, dict) or v.get("episode") != 1:
            continue
        try:
            s_int = int(v.get("season"))
        except (ValueError, TypeError):
            continue
        rel = _parse_date(v.get("released"))
        if s_int > 0 and rel:
            season_starts[s_int] = rel

    start = _parse_date(start_date_str)
    if season_starts and start:
        def gap(s_int: int) -> int:
            return abs((season_starts[s_int] - start).days)

        # 2a. Title-suggested season confirmed by its premiere date
        for s_int in title_seasons:
            if s_int in season_starts and gap(s_int) <= _SEASON_PREMIERE_TOLERANCE_DAYS:
                return s_int
        # 2b. Nearest season premiere
        nearest = min(season_starts, key=gap)
        if gap(nearest) <= _SEASON_PREMIERE_TOLERANCE_DAYS:
            return nearest
        return None

    # 3. No dates to verify against
    return title_seasons[0] if title_seasons else None


def _index_tvdb_episodes(
    tvdb_episodes: list[dict] | None,
) -> tuple[dict[int, dict], dict[tuple[int, int], dict], dict[int, dict]]:
    """Build O(1) TVDB episode lookups: by_id, by_(season, ep) (S>0 only), and by_abs (S>0 only)."""
    by_id: dict[int, dict] = {}
    by_se: dict[tuple[int, int], dict] = {}
    by_abs: dict[int, dict] = {}
    for tep in tvdb_episodes or []:
        if not isinstance(tep, dict):
            continue
        tid = tep.get("id")
        if tid is not None:
            try:
                by_id[int(tid)] = tep
            except (ValueError, TypeError):
                pass
        try:
            s_num = int(tep.get("seasonNumber") or 0)
        except (ValueError, TypeError):
            s_num = 0
        if s_num <= 0:
            continue
        try:
            e_num = int(tep.get("number") or 0)
        except (ValueError, TypeError):
            e_num = 0
        if e_num > 0:
            by_se.setdefault((s_num, e_num), tep)
        raw_abs = tep.get("absoluteNumber")
        if raw_abs is None:
            raw_abs = tep.get("absoluteEpisodeNumber")
        try:
            abs_num = int(raw_abs or 0)
        except (ValueError, TypeError):
            abs_num = 0
        if abs_num > 0:
            by_abs.setdefault(abs_num, tep)
    return by_id, by_se, by_abs


def _match_tvdb_episode_with_source(
    anizp_ep: dict,
    ep_num: int,
    ep_season: int | None,
    is_likely_sequel: bool,
    by_id: dict[int, dict],
    by_se: dict[tuple[int, int], dict],
    by_abs: dict[int, dict],
    *,
    allow_season_one_fallback: bool,
    episode_airdate: str | None,
) -> tuple[dict | None, bool]:
    tvdb_ep_id = anizp_ep.get("tvdbId")
    if by_id and tvdb_ep_id is not None:
        try:
            matched = by_id.get(int(tvdb_ep_id))
            if matched is not None:
                return matched, True
        except (ValueError, TypeError):
            pass
    return (
        _match_tvdb_episode(
            anizp_ep,
            ep_num,
            ep_season,
            is_likely_sequel,
            by_id,
            by_se,
            by_abs,
            allow_season_one_fallback=allow_season_one_fallback,
            episode_airdate=episode_airdate,
        ),
        False,
    )


def _match_tvdb_episode(
    anizp_ep: dict,
    ep_num: int,
    ep_season: int | None,
    is_likely_sequel: bool,
    by_id: dict[int, dict],
    by_se: dict[tuple[int, int], dict],
    by_abs: dict[int, dict],
    *,
    allow_season_one_fallback: bool,
    episode_airdate: str | None,
) -> dict | None:
    """Prefer explicit episode mappings and only infer season one when the series supports it."""
    if not by_id and not by_se and not by_abs:
        return None
    tvdb_ep_id = anizp_ep.get("tvdbId")
    if tvdb_ep_id is not None:
        try:
            matched = by_id.get(int(tvdb_ep_id))
            if matched is not None:
                return matched
        except (ValueError, TypeError):
            pass

    if ep_season is not None and ep_season > 0:
        anizp_ep_num = anizp_ep.get("episodeNumber")
        if anizp_ep_num is not None:
            try:
                anizp_ep_int = int(anizp_ep_num)
                if anizp_ep_int > 0:
                    matched = by_se.get((ep_season, anizp_ep_int))
                    if matched is not None:
                        return matched
            except (ValueError, TypeError):
                pass
        matched = by_se.get((ep_season, ep_num))
        if matched is not None:
            return matched

    abs_ep_num = anizp_ep.get("absoluteEpisodeNumber")
    if abs_ep_num is not None:
        try:
            abs_int = int(abs_ep_num)
            if abs_int > 0:
                matched = by_abs.get(abs_int)
                if matched is not None:
                    return matched
        except (ValueError, TypeError):
            pass
    elif not is_likely_sequel and ep_season in (None, 1):
        matched = by_abs.get(ep_num)
        if matched is not None:
            return matched

        if allow_season_one_fallback and tvdb_ep_id is None and anizp_ep.get("seasonNumber") is None:
            candidate = by_se.get((1, ep_num))
            if candidate is not None:
                expected = _parse_date(episode_airdate)
                aired = _parse_date(candidate.get("aired"))
                if expected is None or aired is None or abs((expected - aired).days) <= 1:
                    return candidate

    return None


def _anilist_air_times(show_details: dict | None) -> dict[int, datetime]:
    """AniList airingSchedule (episode -> unix time) as UTC datetimes."""
    raw = (show_details or {}).get("aired") if isinstance(show_details, dict) else None
    out = {}
    for key, at in (raw or {}).items():
        try:
            out[int(key)] = datetime.fromtimestamp(int(at), UTC)
        except (TypeError, ValueError, OverflowError, OSError):
            continue
    return out


def _tvdb_episode_by_air_date(by_se: dict, aired_at: datetime | None) -> dict | None:
    """The one regular TVDB episode that aired within a day of ``aired_at``; None if none or several."""
    if aired_at is None:
        return None
    target = aired_at.date()
    found = [ep for ep in by_se.values() if (d := _parse_date(ep.get("aired"))) and abs((d - target).days) <= 1]
    return found[0] if len(found) == 1 else None


def _resolve_single_tvdb_season(
    subtype: str,
    anizp_episodes: dict,
    attributes: dict,
    cinemeta_data: dict | None,
) -> int | None:
    """Return a single TVDB season (> 0) for split-cour/single-season entries, or None for multi-season/movies."""
    if subtype == "movie":
        return None
    anizp_seasons: set[int] = set()
    if isinstance(anizp_episodes, dict):
        for ep in anizp_episodes.values():
            if isinstance(ep, dict) and ep.get("seasonNumber") is not None:
                try:
                    s_val = int(ep["seasonNumber"])
                    if s_val > 0:
                        anizp_seasons.add(s_val)
                except (ValueError, TypeError):
                    pass
    if len(anizp_seasons) == 1:
        return next(iter(anizp_seasons))
    if len(anizp_seasons) > 1:
        return None
    cin_videos = cinemeta_data.get("videos") if cinemeta_data and isinstance(cinemeta_data.get("videos"), list) else []
    detected = detect_anime_season(
        attributes.get("canonicalTitle") or "",
        attributes.get("titles") or {},
        anizp_episodes,
        cin_videos,
        attributes.get("startDate"),
    )
    return detected if (detected and detected > 0) else None



def unescape_meta_text(meta: dict) -> dict:
    """Decode HTML entities that sources leave in plain text (Kitsu synopses carry "&amp;", "&#39;", ...)."""
    if not isinstance(meta, dict):
        return meta

    def _u(val):
        return html.unescape(val) if isinstance(val, str) and "&" in val else val

    for key in ("name", "description"):
        if key in meta:
            meta[key] = _u(meta[key])
    for video in meta.get("videos") or []:
        if isinstance(video, dict):
            for key in ("title", "name", "overview"):
                if key in video:
                    video[key] = _u(video[key])
    return meta


def is_root_tvdb_entry(
    subtype: str,
    anizp_episodes: dict | None,
    attributes: dict,
    cinemeta_data: dict | None = None,
) -> bool:
    """
    True when a Kitsu entry starts its TVDB series (S1E1), so TVDB's show-level title and synopsis describe it.
    Sequels and split cours (e.g. Bleach TYBW Part 2 = TVDB S17E14+, AoT S3) share one TVDB series, and its
    translation would rename them to the parent show ("Bleach") and show the parent premise as synopsis.
    """
    if (subtype or "").lower() == "movie":
        return True
    # Look at where all of this entry's regular episodes land, not only episode 1: TVDB sometimes orders a season
    # differently (Cowboy Bebop's episode 1 is TVDB S1E14), but the entry that starts the show always contains S1E1,
    # while a split cour / sequel (S1E13+, S2+) never does.
    positions: list[tuple[int, int]] = []
    saw_specials_only = False
    if isinstance(anizp_episodes, dict):
        for key, ep in anizp_episodes.items():
            if not str(key).isdigit() or not isinstance(ep, dict) or ep.get("seasonNumber") is None:
                continue
            try:
                season = int(ep["seasonNumber"])
                ep_in_season = int(ep.get("episodeNumber") or 1)
            except (ValueError, TypeError):
                continue
            if season >= 1:
                positions.append((season, ep_in_season))
            elif season == 0:
                saw_specials_only = True
    if positions:
        season, ep_in_season = min(positions)
        return season == 1 and ep_in_season <= 1
    if saw_specials_only:
        # Mapped only to TVDB specials (S0): usually an OVA filed under a parent show, so its title would be wrong
        return False
    single = _resolve_single_tvdb_season(subtype, anizp_episodes or {}, attributes, cinemeta_data)
    return single in (None, 1)


def _resolve_localized_episode_text(
    norm_lang: str,
    anizp_code: str,
    base_ep_title: str,
    base_overview: str,
    anizp_ep: dict,
    tvdb_ep: dict | None,
    episodes_provider: str,
    title_language: str,
) -> tuple[str, str]:
    """Apply TVDB localized/provider episode title and overview with English fallbacks."""
    tvdb_name = (tvdb_ep.get("name") or "").strip() if tvdb_ep else ""
    tvdb_ov = (tvdb_ep.get("overview") or "").strip() if tvdb_ep else ""

    if norm_lang != "eng":
        anizp_titles = anizp_ep.get("title") if isinstance(anizp_ep.get("title"), dict) else {}
        anizp_en = (anizp_titles.get("en") or "").strip()
        anizp_loc = (anizp_titles.get(anizp_code) or "").strip() if anizp_code else ""
        tvdb_matches_en = bool(tvdb_name and anizp_en and tvdb_name.casefold() == anizp_en.casefold())

        if tvdb_name and not tvdb_matches_en:
            ep_title = tvdb_name
        elif anizp_loc:
            ep_title = anizp_loc
        elif tvdb_name:
            ep_title = tvdb_name
        else:
            ep_title = base_ep_title

        overview = tvdb_ov if tvdb_ov else base_overview
        return ep_title, overview

    if episodes_provider == "tvdb" and tvdb_ep:
        ep_title = tvdb_name if (tvdb_name and title_language == "english") else base_ep_title
        overview = tvdb_ov if tvdb_ov else base_overview
        return ep_title, overview

    return base_ep_title, base_overview


def map_kitsu_to_stremio(
    kitsu_data: dict,
    meta_id: str,
    anizp_data: dict = None,
    mal_id: str = None,
    show_filler_tags: bool = False,
    loop=None,
    cinemeta_data: dict = None,
    fanart_data: dict = None,
    tvdb_data: list[dict] | None = None,
    show_watched_tags: bool = False,
    watched_progress: int = 0,
    canonical_total_episodes: int | None = None,
    title_language: str = "english",
    episodes_provider: str = "anizp",
    backdrop_provider: str = "cinemeta",
    poster_provider: str = "anilist",
    metadata_language: str = "eng",
    tvdb_translation: dict | None = None,
    tvdb_posters: dict | None = None,
    tvdb_episodes: list[dict] | None = None,
    *,
    show_recap_tags: bool = False,
    pending_episode_flags: set[int] | None = None,
    afl_types: dict[int, str] | None = None,
    skip_options: SkipOptions | None = None,
    art_patterns: dict | None = None,
    art_ids: dict | None = None,
    episode_schedule: list[dict] | None = None,
    release_times: list[datetime] | None = None,
    show_details: dict | None = None,
    cast_source: str | None = None,
    cast_items: list[dict] | None = None,
    mal_data: dict | None = None,
    show_page_links: bool = False,
    transport_url: str | None = None,
    tvdb_title_plan: dict | None = None,
    tmdb_logos: list[dict] | None = None,
    english_title: str | None = None,
) -> dict:
    data = kitsu_data.get("data", {})
    if not data:
        return {}

    norm_lang = normalize_metadata_language(metadata_language)
    anizp_code = get_anizp_language_key(norm_lang)

    video_base = f"kitsu:{data.get('id')}"

    attributes = data.get("attributes", {})
    titles = attributes.get("titles", {})
    subtype = (attributes.get("subtype") or "tv").lower()
    anizp_episodes = anizp_data.get("episodes", {}) if anizp_data else {}
    from app.services.english_titles import tidy_english_title

    english_title = tidy_english_title(english_title)

    if title_language == "english":
        title = english_title or titles.get("en") or titles.get("en_us") or attributes.get("canonicalTitle") or titles.get("en_jp") or "Unknown Title"
    elif title_language == "romaji":
        title = titles.get("en_jp") or attributes.get("canonicalTitle") or titles.get("en") or "Unknown Title"
    elif title_language == "japanese":
        title = titles.get("ja_jp") or titles.get("en_jp") or attributes.get("canonicalTitle") or "Unknown Title"
    else:  # default / canonical
        title = attributes.get("canonicalTitle") or titles.get("en") or titles.get("en_jp") or "Unknown Title"
    synopsis = attributes.get("synopsis", "")

    if isinstance(tvdb_translation, dict) and tvdb_translation:
        tvdb_title = (tvdb_translation.get("name") or "").strip()
        tvdb_overview = (tvdb_translation.get("overview") or "").strip()
        if norm_lang != "eng" and tvdb_title:
            title = tvdb_title
        if tvdb_overview:
            synopsis = tvdb_overview

    anizp_images = anizp_data.get("images", []) if anizp_data else []
    tvdb_fanart = None
    anizp_poster = None
    anizp_logo = None
    for img in anizp_images:
        if img.get("coverType") == "Fanart" and not tvdb_fanart:
            tvdb_fanart = img.get("url")
        elif img.get("coverType") == "Poster" and not anizp_poster:
            anizp_poster = img.get("url")
        elif img.get("coverType") in ["Clearlogo", "Logo"] and not anizp_logo:
            img_url = img.get("url") or ""
            # Filter out TheTVDB square icons/avatars (which AniZip mistakenly tags as Clearlogo)
            if "/icons/" not in img_url and "/icon/" not in img_url:
                anizp_logo = img_url

    # Kitsu's newer uploads are 15-minute signed links; skip them so cached metas never point at dead art.
    kitsu_poster = stable_image(attributes.get("posterImage"), "original", "large", "medium")
    al_art = show_details if isinstance(show_details, dict) else {}
    tvdb_poster = None
    if poster_provider == "tvdb" and tvdb_posters:
        from app.services.tvdb import pick_tvdb_poster

        single_season = _resolve_single_tvdb_season(subtype, anizp_episodes, attributes, cinemeta_data)
        tvdb_poster = pick_tvdb_poster(tvdb_posters, lang=norm_lang, season_number=single_season)
    poster = tvdb_poster or kitsu_poster or anizp_poster or al_art.get("cover") or ""
    kitsu_cover = stable_image(attributes.get("coverImage"), "original", "large", "medium") or al_art.get("banner") or None

    cin_bg = cinemeta_data.get("background") if cinemeta_data else None
    fanarttv_bg = None
    if fanart_data:
        from app.services.fanart import pick_fanart_background
        fanarttv_bg = pick_fanart_background(fanart_data)

    tvdb_api_bg = None
    if tvdb_data:
        from app.services.tvdb import pick_tvdb_background
        tvdb_api_bg = pick_tvdb_background(tvdb_data)

    chosen_bg = pick_backdrop(
        backdrop_provider,
        sources={
            "fanarttv": fanarttv_bg,
            "cinemeta": cin_bg,
            "tvdb": tvdb_api_bg or tvdb_fanart,
            "kitsu": kitsu_cover,
        },
        disallow=poster,
    )
    background = chosen_bg or poster

    imdb_id = clean_imdb_id(anizp_data.get("mappings", {}).get("imdb_id") if anizp_data else None)

    from app.services.tmdb_images import resolve_logo_url

    metahub_logo = f"https://images.metahub.space/logo/medium/{imdb_id}/img" if imdb_id else None
    cinemeta_logo = cinemeta_data.get("logo") if cinemeta_data else None
    logo = resolve_logo_url(
        tmdb_logos,
        title_language=title_language,
        metadata_language=metadata_language,
        anizp_logo=anizp_logo,
        cinemeta_logo=cinemeta_logo,
        metahub_logo=metahub_logo,
    )

    average_rating = attributes.get("averageRating")
    rating = str(round(float(average_rating) / 10.0, 1)) if average_rating else None

    # Release info (Year)
    start_date = attributes.get("startDate")
    end_date = attributes.get("endDate")
    release_info = None
    if start_date:
        release_info = start_date[:4]
        if end_date:
            # One year for movies and shows that started and ended in the same year ("2026", not "2026-2026")
            if end_date[:4] != start_date[:4]:
                release_info += f"-{end_date[:4]}"
        elif subtype != "movie":
            release_info += "-"

    # Media Type
    media_type = "movie" if subtype == "movie" else "series"
    anime_status = (attributes.get("status") or "").lower()

    # Videos / Episodes List
    patterns = art_patterns or {}
    values = dict(art_ids or {})
    entry_season = None
    thumbnail_pattern = patterns.get("thumbnail")
    videos = []
    included = kitsu_data.get("included") or []

    # Filter and sort episodes by number
    episodes_data = []
    for item in included:
        if item.get("type") == "episodes":
            episodes_data.append(item)

    if subtype == "movie":
        videos.append(
            {
                "id": video_base,
                "title": title,
                "episode": 1,
                "season": 1,
                "released": _normalize_iso_released(start_date),
                "overview": synopsis,
                "thumbnail": fill_art_pattern(thumbnail_pattern, {**values, "entry_episode": 1}) or background or poster,
            }
        )
    else:
        # Determine the maximum episode number we should display to prevent truncation
        kitsu_ep_count = attributes.get("episodeCount") or 0

        max_kitsu_ep = 0
        if episodes_data:
            ep_nums = []
            real_nums = []
            for x in episodes_data:
                ep_attrs = x.get("attributes") or {}
                raw_n = ep_attrs.get("number")
                if raw_n is not None:
                    try:
                        number = int(raw_n)
                    except (ValueError, TypeError):
                        continue
                    ep_nums.append(number)
                    if ep_attrs.get("airdate") or ep_attrs.get("canonicalTitle") or any((ep_attrs.get("titles") or {}).values()):
                        real_nums.append(number)
            # Kitsu pre-creates empty records far ahead for long runners (One Piece: 1421 for ~1180 aired),
            # so count only episodes with a date or title when there are any.
            if ep_nums:
                max_kitsu_ep = max(real_nums or ep_nums)

        max_anizp_ep = 0
        if anizp_episodes:
            try:
                max_anizp_ep = max([int(k) for k in anizp_episodes.keys() if k.isdigit()])
            except ValueError:
                pass

        anizp_ep_count = anizp_data.get("episodeCount") if isinstance(anizp_data, dict) else None
        total_ep = max(kitsu_ep_count, max_kitsu_ep, max_anizp_ep)
        if (
            type(kitsu_ep_count) is int
            and kitsu_ep_count > 0
            and type(anizp_ep_count) is int
            and anizp_ep_count == kitsu_ep_count
            and anime_status == "finished"
        ):
            total_ep = min(total_ep, kitsu_ep_count)
        if total_ep == 0:
            total_ep = canonical_total_episodes if (canonical_total_episodes and canonical_total_episodes > 0) else 12
        elif canonical_total_episodes and canonical_total_episodes > 0:
            total_ep = min(total_ep, canonical_total_episodes)

        # Create a mapping of episode number to Kitsu episode data for O(1) lookup
        kitsu_ep_map = {}
        for ep in episodes_data:
            num = ep.get("attributes", {}).get("number")
            if num:
                try:
                    kitsu_ep_map[int(num)] = ep
                except (ValueError, TypeError):
                    pass

        # Build Cinemeta episode thumbnail and release date maps: (season, episode) -> value
        cinemeta_ep_thumbs = {}
        cinemeta_ep_released = {}
        cin_seasons = set()
        cin_videos = cinemeta_data.get("videos") if cinemeta_data and isinstance(cinemeta_data.get("videos"), list) else []
        for v in cin_videos:
            s = v.get("season")
            e = v.get("episode")
            thumb = v.get("thumbnail")
            rel = v.get("released")
            if s is not None and e is not None:
                try:
                    s_int = int(s)
                    e_int = int(e)
                    cin_seasons.add(s_int)
                    if thumb:
                        cinemeta_ep_thumbs[(s_int, e_int)] = thumb
                    if rel:
                        cinemeta_ep_released[(s_int, e_int)] = rel
                except (ValueError, TypeError):
                    pass

        detected_season = detect_anime_season(
            attributes.get("canonicalTitle") or "",
            attributes.get("titles") or {},
            anizp_episodes,
            cin_videos,
            start_date,
        )

        canonical_title = (attributes.get("canonicalTitle") or "").lower()
        cin_s1_start = cinemeta_ep_released.get((1, 1))
        cin_s1_year = int(cin_s1_start[:4]) if cin_s1_start and cin_s1_start[:4].isdigit() else None
        anime_start_year = int(start_date[:4]) if start_date and len(start_date) >= 4 and start_date[:4].isdigit() else None

        # Determine if this anime is a sequel or spinoff to prevent wrongly defaulting to Season 1
        is_likely_sequel = False
        if detected_season is not None and detected_season > 1:
            is_likely_sequel = True
        elif any(
            re.search(rf"\b{re.escape(marker)}\b", canonical_title)
            for marker in [
                "season 2",
                "season 3",
                "season 4",
                "season 5",
                "2nd season",
                "3rd season",
                "4th season",
                "part 2",
                "part 3",
                "part 4",
                "cour 2",
                "arc",
                "hen",
                "act 2",
                "kessen",
                "sensou",
            ]
        ):
            is_likely_sequel = True
        elif anime_start_year and cin_s1_year and (anime_start_year - cin_s1_year >= 2):
            is_likely_sequel = True

        if patterns:
            mapped_season = values.get("tvdb_season")
            entry_season = entry_art_season(
                mapped_season, canonical_title, likely_sequel=is_likely_sequel or subtype in {"ova", "special"},
            )

        tvdb_by_id, tvdb_by_se, tvdb_by_abs = _index_tvdb_episodes(tvdb_episodes)
        anilist_air_times = _anilist_air_times(show_details)
        allow_season_one_fallback = False
        if subtype == "tv" and detected_season is None and not is_likely_sequel:
            tvdb_premiere = _parse_date(tvdb_by_se.get((1, 1), {}).get("aired"))
            kitsu_premiere = _parse_date(start_date)
            if tvdb_premiere is not None and kitsu_premiere is not None:
                allow_season_one_fallback = abs((tvdb_premiere - kitsu_premiere).days) <= 1
            else:
                allow_season_one_fallback = {season for season, _ in tvdb_by_se} == {1}

        episode_context = {}
        baseline_dates = {}
        for ep_num in range(1, total_ep + 1):
            anizp_ep = anizp_episodes.get(str(ep_num)) or {}
            attrs = kitsu_ep_map.get(ep_num, {}).get("attributes", {})
            # Determine season for this specific episode (falling back to show-level detected_season)
            ep_season = None
            if anizp_ep.get("seasonNumber") is not None:
                try:
                    s_candidate = int(anizp_ep["seasonNumber"])
                    if s_candidate > 0:
                        ep_season = s_candidate
                except (ValueError, TypeError):
                    pass
            if ep_season is None:
                ep_season = detected_season

            # Match Cinemeta episode thumbnail and release date safely
            cinemeta_thumb = None
            cin_released = None
            if cinemeta_ep_thumbs or cinemeta_ep_released:
                if ep_season is not None:
                    cinemeta_thumb = cinemeta_ep_thumbs.get((ep_season, ep_num))
                    cin_released = cinemeta_ep_released.get((ep_season, ep_num))
                elif not is_likely_sequel and cin_seasons == {1}:
                    # Only fall back to Season 1 if Cinemeta has ONLY 1 season and start years align
                    if anime_start_year is None or (cin_s1_year and abs(anime_start_year - cin_s1_year) <= 1):
                        cinemeta_thumb = cinemeta_ep_thumbs.get((1, ep_num))
                        cin_released = cinemeta_ep_released.get((1, ep_num))

            episode_context[ep_num] = (ep_season, cinemeta_thumb)
            al_time = anilist_air_times.get(ep_num)
            baseline_dates[ep_num] = _episode_release_date(
                attrs.get("airdate") or anizp_ep.get("airdate") or cin_released,
                anizp_ep.get("airDateUtc") or (al_time.strftime("%Y-%m-%dT%H:%M:%S+00:00") if al_time else None),
            )

        now = datetime.now(UTC)
        releases = schedule_overrides(
            episode_schedule or (), baseline_dates, now,
        ) if episode_schedule else {}
        unreleased = anime_status in {"upcoming", "unreleased", "not_yet_released"}
        now_release = ReleaseDate(now)
        last_release = None
        hide_options = skip_options if skip_options and total_ep > 1 else SkipOptions()
        need_recap = show_recap_tags or hide_options.recap
        hidden_numbers = set()
        for i in range(1, total_ep + 1):
            ep_num = i
            kitsu_ep = kitsu_ep_map.get(i)
            anizp_ep = anizp_episodes.get(str(i)) or {}

            # Extract attributes from Kitsu episode if available
            attrs = kitsu_ep.get("attributes", {}) if kitsu_ep else {}
            anizp_ep_titles = anizp_ep.get("title") if isinstance(anizp_ep.get("title"), dict) else {}

            if title_language == "english":
                base_ep_title = (
                    anizp_ep_titles.get("en")
                    or attrs.get("canonicalTitle")
                    or anizp_ep_titles.get("x-jat")
                    or f"Episode {ep_num}"
                )
            elif title_language == "romaji":
                base_ep_title = (
                    anizp_ep_titles.get("x-jat")
                    or attrs.get("canonicalTitle")
                    or anizp_ep_titles.get("en")
                    or f"Episode {ep_num}"
                )
            elif title_language == "japanese":
                base_ep_title = (
                    anizp_ep_titles.get("ja")
                    or anizp_ep_titles.get("x-jat")
                    or attrs.get("canonicalTitle")
                    or f"Episode {ep_num}"
                )
            else:  # default / canonical
                base_ep_title = (
                    attrs.get("canonicalTitle")
                    or anizp_ep_titles.get("en")
                    or anizp_ep_titles.get("x-jat")
                    or f"Episode {ep_num}"
                )

            ep_season, cinemeta_thumb = episode_context[ep_num]

            tvdb_ep, tvdb_matched_by_id = _match_tvdb_episode_with_source(
                anizp_ep,
                ep_num,
                ep_season,
                is_likely_sequel,
                tvdb_by_id,
                tvdb_by_se,
                tvdb_by_abs,
                allow_season_one_fallback=allow_season_one_fallback,
                episode_airdate=attrs.get("airdate") or anizp_ep.get("airdate"),
            )
            planned_tvdb = False
            if tvdb_title_plan and not anizp_ep:
                # The season-number guess above can't see split cours (Part 2 ep 1 = TVDB ep 13), so the plan wins.
                tvdb_ep = tvdb_by_se.get((tvdb_title_plan["season"], tvdb_title_plan["offset"] + ep_num))
                planned_tvdb = tvdb_ep is not None
                tvdb_matched_by_id = False
            if not planned_tvdb and not anizp_ep:
                # No plan (TVDB numbering differs, or more episodes than TVDB lists): pair by AniList air date.
                dated = _tvdb_episode_by_air_date(tvdb_by_se, anilist_air_times.get(ep_num))
                if dated is not None:
                    tvdb_ep, planned_tvdb, tvdb_matched_by_id = dated, True, False

            release_date, delayed = releases.get(ep_num, (baseline_dates[ep_num], False))
            if release_date and (
                (anime_start_year and release_date.at.year < anime_start_year)
                or (last_release and release_date.precedes(last_release))
                or (unreleased and release_date.precedes(now_release))
            ):
                release_date = None

            released = release_date.isoformat() if release_date else None
            if release_date and not delayed:
                last_release = release_date
            if release_times is not None and release_date and release_date.exact and not delayed:
                release_times.append(release_date.at)

            # If the anime or episode is unreleased (air date in future), Cinemeta's Metahub
            # thumbnail link is pre-computed and guaranteed to 404 on Metahub/TMDB.
            # Suppress cinemeta_thumb so it falls back to backdrop (background) or real preview stills.
            if cinemeta_thumb:
                if unreleased or (release_date and release_date.at.date() > now.date()):
                    cinemeta_thumb = None
                elif release_date is None and (delayed or is_likely_sequel):
                    cinemeta_thumb = None

            # A matched TVDB screencap beats Cinemeta's Metahub link, which is guessed and 404s on new seasons.
            tvdb_thumb = (tvdb_ep.get("image") or None) if (tvdb_ep and (planned_tvdb or tvdb_matched_by_id)) else None
            if episodes_provider == "kitsu":
                base_overview = attrs.get("synopsis") or anizp_ep.get("overview") or anizp_ep.get("summary") or ""
                thumbnail = (
                    stable_image(attrs.get("thumbnail"), "original", "large")
                    or anizp_ep.get("image")
                    or tvdb_thumb
                    or cinemeta_thumb
                    or background
                )
            else:  # anizp, mal, or default
                base_overview = anizp_ep.get("overview") or anizp_ep.get("summary") or attrs.get("synopsis") or ""
                thumbnail = (
                    anizp_ep.get("image")
                    or stable_image(attrs.get("thumbnail"), "original", "large")
                    or tvdb_thumb
                    or cinemeta_thumb
                    or background
                )

            if thumbnail_pattern:
                season = anizp_ep.get("seasonNumber")
                episode = anizp_ep.get("episodeNumber")
                if str(season) == "0" or str(values.get("tvdb_season")) == "0":
                    season = episode = None
                elif season is None and episode:
                    season = entry_season
                thumbnail = fill_art_pattern(thumbnail_pattern, {
                    **values,
                    "season": season,
                    "episode": episode,
                    "absolute_episode": anizp_ep.get("absoluteEpisodeNumber"),
                    "entry_episode": ep_num,
                }) or thumbnail

            ep_title, overview = _resolve_localized_episode_text(
                norm_lang,
                anizp_code,
                base_ep_title,
                base_overview,
                anizp_ep,
                tvdb_ep,
                episodes_provider,
                title_language,
            )
            ep_title = tidy_english_title(ep_title) or ep_title
            # Last-resort TVDB text only fills blanks; Kitsu/ani.zip titles always win once they exist.
            if planned_tvdb and norm_lang == "eng":
                tvdb_name = (tvdb_ep.get("name") or "").strip()
                if tvdb_name and title_language == "english" and ep_title == f"Episode {ep_num}":
                    ep_title = tvdb_name
                if not overview:
                    overview = (tvdb_ep.get("overview") or "").strip()

            afl_type = afl_types.get(ep_num) if afl_types else None
            flags = None
            need_filler = afl_type is None and (show_filler_tags or hide_options.filler)
            if mal_id and (need_recap or need_filler):
                from app.services.db import get_jikan_episode_flags

                flags = get_jikan_episode_flags(mal_id, ep_num)
                if flags is None or (need_recap and flags["recap"] is None):
                    if pending_episode_flags is not None:
                        pending_episode_flags.add(ep_num)
                    if loop and loop.is_running():
                        from app.routes.catalog import background_fetch_and_cache_filler, currently_fetching_pairs

                        pair = (str(mal_id), ep_num)
                        if pair not in currently_fetching_pairs:
                            currently_fetching_pairs.add(pair)
                            fetch = background_fetch_and_cache_filler(mal_id, ep_num)
                            try:
                                asyncio.run_coroutine_threadsafe(fetch, loop)
                            except RuntimeError:
                                fetch.close()
                                currently_fetching_pairs.discard(pair)
            if hide_options.any and is_hidden(hide_options, afl_type, flags) is True:
                hidden_numbers.add(ep_num)
            label_flags = None if show_recap_tags and flags and flags["recap"] is None else flags
            if show_recap_tags and label_flags and label_flags["recap"]:
                ep_title = f"[Recap] {ep_title}"
            elif show_filler_tags:
                if afl_type == "mixed":
                    ep_title = f"[Mixed] {ep_title}"
                elif afl_type == "filler" or (afl_type is None and label_flags and label_flags["filler"]):
                    ep_title = f"[Filler] {ep_title}"
            if show_watched_tags and ep_num <= watched_progress:
                ep_title = f"[Watched] {ep_title}"

            delayed_without_date = delayed and released is None
            if delayed_without_date:
                ep_title = f"[Delayed] {ep_title}"
            videos.append(
                {
                    "id": f"{video_base}:{ep_num}",
                    "title": ep_title,
                    "episode": ep_num,
                    "season": 1,
                    **({} if delayed_without_date else {"released": released}),
                    "overview": overview,
                    "thumbnail": thumbnail,
                }
            )

        if hidden_numbers and len(hidden_numbers) < len(videos):
            videos = [video for video in videos if video["episode"] not in hidden_numbers]

    genres = ["Anime"]
    raw_genres = (show_details.get("genres") if isinstance(show_details, dict) else None) or (
        cinemeta_data.get("genres") if cinemeta_data else None
    ) or []
    for g in raw_genres:
        if g and g not in genres:
            genres.append(g)

    enc_manifest = urllib.parse.quote(transport_url, safe="") if (show_page_links and transport_url) else None

    def _search_link(name: str, category: str) -> dict:
        return {
            "name": name,
            "category": category,
            "url": f"stremio:///search?search={urllib.parse.quote(name, safe='')}",
        }

    def _person_link(name: str, category: str, person_id: str | None = None) -> dict:
        if enc_manifest and person_id:
            link_id = str(person_id).replace(":", "-", 1)
            return {
                "name": name,
                "category": category,
                "url": f"stremio:///discover/{enc_manifest}/anime/anisync_person?genre={urllib.parse.quote(link_id, safe='')}",
            }
        return _search_link(name, category)

    cinemeta_cast_links = [
        link for link in ((cinemeta_data or {}).get("links") or [])
        if isinstance(link, dict) and link.get("category") == "Cast"
    ]
    cinemeta_app_cast = [{"name": link["name"]} for link in cinemeta_cast_links[:12] if link.get("name")]

    norm_cast = normalize_cast_source(cast_source)
    links = []
    app_extras = {}

    if enc_manifest:
        for genre in genres:
            if genre in ANILIST_GENRE_SET:
                links.append({
                    "name": genre,
                    "category": "Genres",
                    "url": f"stremio:///discover/{enc_manifest}/anime/anisync_genre?genre={urllib.parse.quote(genre, safe='')}",
                })
        for studio in (show_details or {}).get("studios") or []:
            if isinstance(studio, dict) and studio.get("id") and studio.get("name"):
                studio_val = f"al-{studio['id']}"
                links.append({
                    "name": studio["name"],
                    "category": "Studios",
                    "url": f"stremio:///discover/{enc_manifest}/anime/anisync_studio?genre={urllib.parse.quote(studio_val, safe='')}",
                })

    if norm_cast == "cinemeta":
        links.extend(cinemeta_cast_links)
        if cinemeta_app_cast:
            app_extras["cast"] = cinemeta_app_cast
    elif norm_cast != "off":
        raw_cast = (show_details.get("characters") if isinstance(show_details, dict) else None) if norm_cast == "anilist" else cast_items
        valid_cast = [
            c for c in (raw_cast or [])
            if isinstance(c, dict) and isinstance(c.get("va_name"), str) and c["va_name"].strip()
        ][:12]
        if valid_cast:
            app_extras["cast"] = [
                {
                    "name": c["va_name"].strip(),
                    "character": c.get("character") or "",
                    "photo": c.get("va_image"),
                }
                for c in valid_cast
            ]
            # One actor can voice several characters; Stremio shows each name once.
            seen_names = set()
            for c in valid_cast:
                name = c["va_name"].strip()
                if name.casefold() not in seen_names:
                    seen_names.add(name.casefold())
                    links.append(_person_link(name, "Cast", c.get("va_id")))
        else:
            links.extend(cinemeta_cast_links)
            if cinemeta_app_cast:
                app_extras["cast"] = cinemeta_app_cast

    staff = (show_details.get("staff") if isinstance(show_details, dict) else None) or []
    directors = [s for s in staff if isinstance(s, dict) and s.get("role") == "Director" and s.get("name")]
    writers = [s for s in staff if isinstance(s, dict) and s.get("role") == "Original Creator" and s.get("name")]
    if directors:
        app_extras["directors"] = [{"name": d["name"]} for d in directors]
        links.extend(_person_link(d["name"], "Directors", f"al-{d['id']}" if d.get("id") else None) for d in directors)
    if writers:
        app_extras["writers"] = [{"name": w["name"]} for w in writers]
        links.extend(_person_link(w["name"], "Writers", f"al-{w['id']}" if w.get("id") else None) for w in writers)

    resolved_kitsu_id = str(data.get("id") or "").strip()
    if enc_manifest and resolved_kitsu_id:
        links.append({
            "name": "More like this",
            "category": "Similar",
            "url": f"stremio:///discover/{enc_manifest}/{media_type}/anisync_similar?similar={urllib.parse.quote(f'kitsu:{resolved_kitsu_id}', safe=':')}",
        })

    trailer_id = (
        valid_youtube_id(attributes.get("youtubeVideoId"))
        or valid_youtube_id((show_details or {}).get("trailer") if isinstance(show_details, dict) else None)
        or valid_youtube_id(((mal_data or {}).get("trailer") or {}).get("youtube_id"))
    )

    meta_obj = {
        "id": meta_id,
        "name": title,
        "type": media_type,
        "poster": poster,
        "background": background,
        "imdbRating": rating,
        "description": synopsis,
        "videos": videos,
        "genres": genres,
        "links": links,
    }
    if meta_obj.get("type") == "movie" and imdb_id and _RE_IMDB_ID.match(imdb_id):
        meta_obj["imdb_id"] = imdb_id
    if trailer_id:
        meta_obj["trailers"] = [{"source": trailer_id, "type": "Trailer"}]
        meta_obj["trailerStreams"] = [{"title": "Trailer", "ytId": trailer_id}]
    if app_extras:
        meta_obj["app_extras"] = app_extras
    if release_info:
        meta_obj["releaseInfo"] = release_info
    if patterns:
        values["season"] = entry_season
        meta_obj["background"] = fill_art_pattern(patterns.get("background"), values) or background
        logo = fill_art_pattern(patterns.get("logo"), values) or logo
    if logo:
        meta_obj["logo"] = logo

    return meta_obj

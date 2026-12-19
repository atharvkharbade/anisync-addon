"""Basic show pages for MAL/AniList entries that Kitsu does not have yet.

Every full show page is built from Kitsu. Brand-new or obscure titles in a user's list can be
missing there, and used to open as an empty page. This builds a plain page from AniList (or Jikan
for MAL-only titles): title, art, synopsis, genres and numbered episodes, so the entry still opens
and its episodes still sync through the mal:/anilist: video IDs.
"""

import asyncio
import html
import re
import time
from datetime import UTC, datetime

from app.api import anilist as anilist_api
from app.api import jikan as jikan_api
from app.lib.log import get_logger

logger = get_logger("meta")

_TTL = 3600.0
_cache: dict[tuple[str, str], tuple[float, dict | None]] = {}
_TAG_RE = re.compile(r"<[^>]+>")

_QUERY = """
query ($id: Int, $idMal: Int) {
  Media(id: $id, idMal: $idMal, type: ANIME) {
    id
    idMal
    title { english romaji native }
    description(asHtml: false)
    coverImage { extraLarge large }
    bannerImage
    episodes
    format
    status
    isAdult
    startDate { year month day }
    genres
    nextAiringEpisode { episode }
  }
}
"""


def _clean_text(text) -> str:
    if not isinstance(text, str):
        return ""
    text = _TAG_RE.sub("", text.replace("<br>", "\n").replace("<br />", "\n"))
    return html.unescape(text).strip()


def _iso_date(year, month=None, day=None) -> str | None:
    try:
        if not year:
            return None
        return datetime(int(year), int(month or 1), int(day or 1), tzinfo=UTC).isoformat().replace("+00:00", "Z")
    except (TypeError, ValueError):
        return None


def _pick_title(titles: dict, title_language: str) -> str:
    english, romaji, native = (str(titles.get(key) or "").strip() for key in ("english", "romaji", "native"))
    if title_language == "japanese":
        return native or romaji or english
    if title_language == "romaji":
        return romaji or english or native
    return english or romaji or native


def _episodes(meta_id: str, count: int, released: str | None) -> list[dict]:
    return [
        {
            "id": f"{meta_id}:{number}",
            "title": f"Episode {number}",
            "season": 1,
            "episode": number,
            **({"released": released} if released else {}),
        }
        for number in range(1, max(0, min(count, 3000)) + 1)
    ]


def _from_anilist(meta_id: str, media: dict, title_language: str) -> dict | None:
    titles = media.get("title") if isinstance(media.get("title"), dict) else {}
    name = _pick_title(titles, title_language)
    if not name:
        return None
    start = media.get("startDate") if isinstance(media.get("startDate"), dict) else {}
    released = _iso_date(start.get("year"), start.get("month"), start.get("day"))
    is_movie = (media.get("format") or "").upper() == "MOVIE"
    count = media.get("episodes") if isinstance(media.get("episodes"), int) else 0
    next_airing = media.get("nextAiringEpisode") if isinstance(media.get("nextAiringEpisode"), dict) else {}
    if isinstance(next_airing.get("episode"), int) and next_airing["episode"] > 1:
        count = next_airing["episode"] - 1  # only episodes that have aired
    cover = media.get("coverImage") if isinstance(media.get("coverImage"), dict) else {}
    poster = cover.get("extraLarge") or cover.get("large") or None
    meta = {
        "id": meta_id,
        "type": "movie" if is_movie else "series",
        "name": name,
        "poster": poster,
        "background": media.get("bannerImage") or poster,
        "description": _clean_text(media.get("description")),
        "genres": [g for g in media.get("genres") or [] if isinstance(g, str)],
        "releaseInfo": str(start.get("year")) if start.get("year") else None,
        "released": released,
    }
    if not is_movie:
        meta["videos"] = _episodes(meta_id, count, released)
    return {key: value for key, value in meta.items() if value not in (None, "")}


def _from_jikan(meta_id: str, data: dict, title_language: str) -> dict | None:
    titles = {
        "english": data.get("title_english"),
        "romaji": data.get("title"),
        "native": data.get("title_japanese"),
    }
    name = _pick_title(titles, title_language)
    if not name:
        return None
    aired_obj = data.get("aired")
    aired_prop = aired_obj.get("prop") if isinstance(aired_obj, dict) else None
    aired = (aired_prop.get("from") or {}) if isinstance(aired_prop, dict) else {}
    if not isinstance(aired, dict):
        aired = {}
    released = _iso_date(aired.get("year"), aired.get("month"), aired.get("day"))
    is_movie = (data.get("type") or "").lower() == "movie"
    images = ((data.get("images") or {}).get("jpg") or {}) if isinstance(data.get("images"), dict) else {}
    poster = images.get("large_image_url") or images.get("image_url") or None
    count = data.get("episodes") if isinstance(data.get("episodes"), int) else 0
    meta = {
        "id": meta_id,
        "type": "movie" if is_movie else "series",
        "name": name,
        "poster": poster,
        "background": poster,
        "description": _clean_text(data.get("synopsis")),
        "genres": [g.get("name") for g in data.get("genres") or [] if isinstance(g, dict) and g.get("name")],
        "releaseInfo": str(aired.get("year")) if aired.get("year") else None,
        "released": released,
    }
    if not is_movie:
        meta["videos"] = _episodes(meta_id, count, released)
    return {key: value for key, value in meta.items() if value not in (None, "")}


async def build_fallback_meta(
    meta_id: str, *, mal_id: str | None, anilist_id: str | None, title_language: str = "english", hide_adult: bool = True,
) -> dict | None:
    """Plain show page from AniList, else Jikan (MAL only). None when neither knows the title."""
    key = (meta_id, title_language, bool(hide_adult))
    hit = _cache.get(key)
    if hit and hit[0] > time.monotonic():
        return hit[1]

    meta = None
    try:
        variables = {"id": int(anilist_id)} if anilist_id else {"idMal": int(mal_id)}
        # Leave room for the Jikan fallback inside the ~2.5 s page budget.
        data = await asyncio.wait_for(anilist_api._gql(None, _QUERY, variables, timeout=1.5), timeout=1.5)
        media = ((data or {}).get("data") or {}).get("Media")
        if isinstance(media, dict):
            if hide_adult and media.get("isAdult"):
                return None
            meta = _from_anilist(meta_id, media, title_language)
    except Exception as error:
        logger.debug("Fallback meta: AniList lookup failed for %s: %s", meta_id, type(error).__name__)

    if meta is None and mal_id:
        try:
            data = await asyncio.wait_for(jikan_api.get_anime_by_id(mal_id), timeout=2.5)
            if isinstance(data, dict):
                if hide_adult and any(
                    isinstance(g, dict) and g.get("name") == "Hentai" for g in data.get("explicit_genres") or []
                ):
                    return None
                meta = _from_jikan(meta_id, data, title_language)
        except Exception as error:
            logger.debug("Fallback meta: Jikan lookup failed for %s: %s", meta_id, type(error).__name__)

    if len(_cache) > 2000:
        _cache.clear()
    _cache[key] = (time.monotonic() + (_TTL if meta else 300.0), meta)
    return meta

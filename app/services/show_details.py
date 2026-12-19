import asyncio
import datetime
import re

import httpx

from app.lib.anilist_covers import best_cover
from app.api import anilist as anilist_api
from app.api import jikan as jikan_api
from app.lib.log import get_logger
from app.services.http import get_client
from app.services.recommendations.shared_cache import AniListBudget
from config import Config

logger = get_logger("meta")

CAST_SOURCES = ("anilist", "mal", "kitsu", "cinemeta", "off")
_YOUTUBE_ID_RE = re.compile(r"^[A-Za-z0-9_-]{11}$")
_SHOW_DETAILS_COLLECTION = "show_details_cache"
_CAST_CAP = 12

SHOW_DETAILS_QUERY = """
query ($id: Int, $idMal: Int) {
  Media(id: $id, idMal: $idMal, type: ANIME) {
    id
    status
    title {
      english
    }
    genres
    coverImage {
      extraLarge
      large
    }
    bannerImage
    airingSchedule(perPage: 50) {
      nodes {
        episode
        airingAt
      }
    }
    nextAiringEpisode {
      episode
      airingAt
    }
    trailer {
      id
      site
    }
    studios(isMain: true) {
      nodes {
        id
        name
        isAnimationStudio
      }
    }
    staff(perPage: 25, sort: [RELEVANCE, ID]) {
      edges {
        role
        node {
          id
          name {
            full
            userPreferred
          }
        }
      }
    }
    characters(sort: [ROLE, RELEVANCE, ID], perPage: 25) {
      edges {
        role
        node {
          id
          name {
            full
            userPreferred
          }
          image {
            large
            medium
          }
        }
        voiceActors(language: JAPANESE, sort: [RELEVANCE, ID]) {
          id
          name {
            full
            userPreferred
          }
          image {
            large
            medium
          }
        }
      }
    }
  }
}
"""


def normalize_cast_source(value: str | None) -> str:
    cleaned = (value or "").strip().lower()
    return cleaned if cleaned in CAST_SOURCES else "anilist"


def valid_youtube_id(value: str | None) -> str | None:
    if not isinstance(value, str):
        return None
    candidate = value.strip()
    return candidate if _YOUTUBE_ID_RE.match(candidate) else None


def _now_naive_utc() -> datetime.datetime:
    return datetime.datetime.now(datetime.UTC).replace(tzinfo=None)


def _to_naive_utc(dt) -> datetime.datetime | None:
    if not isinstance(dt, datetime.datetime):
        return None
    if dt.tzinfo is not None:
        return dt.astimezone(datetime.UTC).replace(tzinfo=None)
    return dt


def _empty_details(*, degraded: bool = False) -> dict:
    out = {
        "genres": [],
        "studios": [],
        "staff": [],
        "characters": [],
        "trailer": None,
        "cover": "",
        "banner": "",
        "aired": {},
    }
    if degraded:
        out["degraded"] = True
    return out


def _ttl_for_anilist_status(status: str | None, *, is_empty: bool) -> datetime.timedelta:
    if is_empty:
        return datetime.timedelta(hours=6)
    if (status or "").strip().upper() in ("FINISHED", "CANCELLED"):
        return datetime.timedelta(days=30)
    if (status or "").strip().upper() == "RELEASING":
        # Air times move (delays, new episodes), so airing shows refresh twice a day.
        return datetime.timedelta(hours=12)
    return datetime.timedelta(days=3)


def _ttl_for_cast(*, is_finished: bool, is_empty: bool) -> datetime.timedelta:
    if is_empty:
        return datetime.timedelta(hours=6)
    return datetime.timedelta(days=30) if is_finished else datetime.timedelta(days=3)


def _person_name(node: dict | None) -> str:
    if not isinstance(node, dict):
        return ""
    name = node.get("name")
    if isinstance(name, str):
        return name.strip()
    if isinstance(name, dict):
        return (name.get("full") or name.get("userPreferred") or "").strip()
    return ""


def _image_url(image: dict | None) -> str | None:
    if not isinstance(image, dict):
        return None
    url = image.get("large") or image.get("medium") or image.get("original")
    return url.strip() if isinstance(url, str) and url.strip() else None


def _parse_anilist_media(media: dict) -> dict:
    genres = [g.strip() for g in (media.get("genres") or []) if isinstance(g, str) and g.strip()]

    studios = []
    seen_studios = set()
    for node in (media.get("studios") or {}).get("nodes") or []:
        if not isinstance(node, dict):
            continue
        if not node.get("isAnimationStudio", True):
            continue
        sid = node.get("id")
        sname = (node.get("name") or "").strip()
        if sid and sname and sid not in seen_studios:
            seen_studios.add(sid)
            studios.append({"id": int(sid) if str(sid).isdigit() else sid, "name": sname})

    staff = []
    seen_staff = set()
    for edge in (media.get("staff") or {}).get("edges") or []:
        if not isinstance(edge, dict):
            continue
        raw_role = (edge.get("role") or "").split("(", 1)[0].strip().casefold()
        if raw_role == "director":
            role = "Director"
        elif raw_role == "original creator":
            role = "Original Creator"
        else:
            continue
        node = edge.get("node") or {}
        pid = node.get("id")
        pname = _person_name(node)
        if pid and pname and (pid, role) not in seen_staff:
            seen_staff.add((pid, role))
            staff.append({"id": int(pid) if str(pid).isdigit() else pid, "name": pname, "role": role})

    char_edges = [e for e in (media.get("characters") or {}).get("edges") or [] if isinstance(e, dict)]
    char_edges.sort(key=lambda e: 0 if (e.get("role") or "").upper() == "MAIN" else 1)

    characters = []
    for edge in char_edges:
        vas = [va for va in (edge.get("voiceActors") or []) if isinstance(va, dict) and _person_name(va)]
        if not vas:
            continue
        va = vas[0]
        va_name = _person_name(va)
        va_raw_id = va.get("id")
        char_node = edge.get("node") or {}
        characters.append(
            {
                "character": _person_name(char_node),
                "character_image": _image_url(char_node.get("image")),
                "va_id": f"al:{va_raw_id}" if va_raw_id is not None else None,
                "va_name": va_name,
                "va_image": _image_url(va.get("image")),
            }
        )
        if len(characters) >= _CAST_CAP:
            break

    trailer_obj = media.get("trailer") or {}
    trailer_id = None
    if isinstance(trailer_obj, dict) and (trailer_obj.get("site") or "").strip().lower() == "youtube":
        trailer_id = valid_youtube_id(trailer_obj.get("id"))

    return {
        "genres": genres,
        "studios": studios,
        "staff": staff,
        "characters": characters,
        "trailer": trailer_id,
        # Fallback art for Kitsu entries whose images come as short-lived signed links.
        "cover": best_cover(media.get("coverImage")),
        "banner": (media.get("bannerImage") or "").strip(),
        # Episode number -> unix air time; dates airing episodes that ani.zip and Kitsu haven't caught up on.
        "aired": _airing_times(media.get("airingSchedule"), media.get("nextAiringEpisode")),
        "english_title": ((media.get("title") or {}).get("english") or "").strip(),
    }


def _airing_times(schedule, next_airing=None) -> dict:
    out = {}
    nodes = schedule.get("nodes") if isinstance(schedule, dict) else None
    # The schedule page holds the first 50 episodes only; long runners (One Piece) need the next one added.
    for node in [*(nodes or []), next_airing]:
        if not isinstance(node, dict):
            continue
        episode, at = node.get("episode"), node.get("airingAt")
        if isinstance(episode, int) and episode > 0 and isinstance(at, int) and at > 0:
            out[str(episode)] = at
    return out


def _read_cache(cache_key: str) -> dict | list | None:
    from app.services.db import db

    col = db.get_collection(_SHOW_DETAILS_COLLECTION)
    now = _now_naive_utc()
    try:
        doc = col.find_one({"key": cache_key})
        exp = _to_naive_utc(doc.get("expires_at")) if doc else None
        if doc and exp and exp > now:
            return doc.get("data")
    except Exception as exc:
        logger.error("Failed to read show_details_cache for %s: %s", cache_key, type(exc).__name__)
    return None


def _write_cache(cache_key: str, data, ttl: datetime.timedelta) -> None:
    from app.services.db import db

    col = db.get_collection(_SHOW_DETAILS_COLLECTION)
    now = _now_naive_utc()
    try:
        col.update_one(
            {"key": cache_key},
            {
                "$set": {
                    "key": cache_key,
                    "data": data,
                    "expires_at": now + ttl,
                    "updated_at": now,
                }
            },
            upsert=True,
        )
    except Exception as exc:
        logger.error("Failed to write show_details_cache for %s: %s", cache_key, type(exc).__name__)


async def get_show_details(anilist_id: int | str | None, mal_id: int | str | None = None) -> dict:
    al_str = str(anilist_id).strip() if anilist_id not in (None, "") else ""
    mal_str = str(mal_id).strip() if mal_id not in (None, "") else ""
    if al_str.isdigit():
        cache_key = f"al:{al_str}"
        variables = {"id": int(al_str)}
    elif mal_str.isdigit():
        cache_key = f"al:mal:{mal_str}"
        variables = {"idMal": int(mal_str)}
    else:
        return _empty_details()

    cached = _read_cache(cache_key)
    # Rows cached before cover/banner/aired were added are refetched once so the fallbacks have data.
    if isinstance(cached, dict) and "cover" in cached and "aired" in cached:
        return dict(cached)

    from app.routes.meta.fetchers import _get_or_start_task

    async def _do_fetch() -> dict:
        budget_token = anilist_api.recommendation_attempt_budget.set(AniListBudget())
        try:
            resp = await anilist_api._gql(None, SHOW_DETAILS_QUERY, variables)
        except anilist_api.AnilistRecommendationDeferred:
            return _empty_details(degraded=True)
        except httpx.HTTPStatusError as exc:
            status = exc.response.status_code if exc.response is not None else None
            if status == 404:
                empty = _empty_details()
                _write_cache(cache_key, empty, _ttl_for_anilist_status(None, is_empty=True))
                return empty
            if status != 429:
                logger.warning("Failed to fetch AniList show details for %s: HTTP %s", cache_key, status if status is not None else "?")
            return _empty_details(degraded=True)
        except Exception as exc:
            logger.warning("Failed to fetch AniList show details for %s: %s", cache_key, type(exc).__name__)
            return _empty_details(degraded=True)
        finally:
            anilist_api.recommendation_attempt_budget.reset(budget_token)

        media = (resp.get("data") or {}).get("Media") if isinstance(resp, dict) else None
        if not isinstance(media, dict):
            empty = _empty_details()
            _write_cache(cache_key, empty, _ttl_for_anilist_status(None, is_empty=True))
            return empty

        parsed = _parse_anilist_media(media)
        ttl = _ttl_for_anilist_status(media.get("status"), is_empty=False)
        _write_cache(cache_key, parsed, ttl)
        resolved_al = media.get("id")
        if resolved_al and f"al:{resolved_al}" != cache_key:
            _write_cache(f"al:{resolved_al}", parsed, ttl)
        return parsed

    task = _get_or_start_task(("show_details", cache_key), _do_fetch)
    return await asyncio.shield(task)


def _given_first(name) -> str:
    """MAL writes names as "Family, Given"; AniList and Kitsu show "Given Family"."""
    name = (name or "").strip()
    family, sep, given = name.partition(", ")
    return f"{given.strip()} {family.strip()}" if sep and given.strip() and "," not in given else name


async def get_mal_cast(mal_id: int | str | None, *, is_finished: bool = False) -> list[dict]:
    mal_str = str(mal_id).strip() if mal_id not in (None, "") else ""
    if not mal_str.isdigit():
        return []
    cache_key = f"mal:v2:{mal_str}"
    cached = _read_cache(cache_key)
    if isinstance(cached, list):
        return list(cached)

    from app.routes.meta.fetchers import _get_or_start_task

    async def _do_fetch() -> list[dict]:
        if not jikan_api.get_jikan_endpoints():
            return []
        try:
            rows = await jikan_api.get_anime_characters(mal_str, raise_on_error=True)
        except Exception as exc:
            logger.warning("Failed to fetch MAL characters for mal_id=%s: %s", mal_str, type(exc).__name__)
            return []

        if not isinstance(rows, list):
            _write_cache(cache_key, [], _ttl_for_cast(is_finished=is_finished, is_empty=True))
            return []

        # Jikan lists characters alphabetically; lead with the main cast, best-known first.
        ordered = sorted(
            (r for r in rows if isinstance(r, dict)),
            key=lambda r: ((r.get("role") or "").lower() != "main", -(r.get("favorites") or 0)),
        )
        characters = []
        for entry in ordered:
            if not isinstance(entry, dict):
                continue
            jp_vas = [
                va
                for va in (entry.get("voice_actors") or [])
                if isinstance(va, dict)
                and (va.get("language") or "").strip().lower() == "japanese"
                and isinstance(va.get("person"), dict)
                and (va["person"].get("name") or "").strip()
            ]
            if not jp_vas:
                continue
            person = jp_vas[0]["person"]
            va_raw_id = person.get("mal_id")
            va_imgs = person.get("images") or {}
            va_jpg = va_imgs.get("jpg") or va_imgs.get("webp") or {}
            char_obj = entry.get("character") or {}
            char_imgs = char_obj.get("images") or {}
            char_jpg = char_imgs.get("jpg") or char_imgs.get("webp") or {}
            characters.append(
                {
                    "character": _given_first(char_obj.get("name")),
                    "character_image": char_jpg.get("image_url") or None,
                    "va_id": f"mal:{va_raw_id}" if va_raw_id is not None else None,
                    "va_name": _given_first(person.get("name")),
                    "va_image": va_jpg.get("image_url") or None,
                }
            )
            if len(characters) >= _CAST_CAP:
                break

        _write_cache(cache_key, characters, _ttl_for_cast(is_finished=is_finished, is_empty=not characters))
        return characters

    task = _get_or_start_task(("mal_cast", cache_key), _do_fetch)
    return await asyncio.shield(task)


async def get_kitsu_cast(kitsu_id: int | str | None, *, is_finished: bool = False) -> dict:
    kitsu_str = str(kitsu_id).strip() if kitsu_id not in (None, "") else ""
    if not kitsu_str.isdigit():
        return {"characters": []}
    cache_key = f"kitsu:{kitsu_str}"
    cached = _read_cache(cache_key)
    if isinstance(cached, list):
        return {"characters": list(cached)}

    from app.routes.meta.fetchers import _get_or_start_task

    url = f"{Config.KITSU_API_BASE}/castings"
    params = {
        "filter[media_id]": kitsu_str,
        "filter[media_type]": "Anime",
        "filter[language]": "Japanese",
        "include": "character,person",
        "sort": "-featured",
        "page[limit]": 20,
    }
    headers = {
        "Accept": "application/vnd.api+json",
        "Content-Type": "application/vnd.api+json",
    }

    async def _do_fetch() -> dict:
        client = get_client()
        try:
            resp = await client.get(url, params=params, headers=headers, timeout=8)
            if resp.status_code == 429 or resp.status_code >= 500:
                if resp.status_code >= 500:
                    logger.warning("Failed to fetch Kitsu castings for kitsu_id=%s: HTTP %s", kitsu_str, resp.status_code)
                return {"characters": [], "degraded": True}
            if resp.status_code == 404:
                _write_cache(cache_key, [], _ttl_for_cast(is_finished=is_finished, is_empty=True))
                return {"characters": []}
            if resp.status_code != 200:
                logger.warning("Failed to fetch Kitsu castings for kitsu_id=%s: HTTP %s", kitsu_str, resp.status_code)
                return {"characters": [], "degraded": True}
            payload = resp.json()
        except Exception as exc:
            logger.warning("Failed to fetch Kitsu castings for kitsu_id=%s: %s", kitsu_str, type(exc).__name__)
            return {"characters": [], "degraded": True}

        if not isinstance(payload, dict):
            _write_cache(cache_key, [], _ttl_for_cast(is_finished=is_finished, is_empty=True))
            return {"characters": []}

        included_map: dict[tuple[str, str], dict] = {}
        for item in payload.get("included") or []:
            if isinstance(item, dict) and item.get("type") and item.get("id") is not None:
                included_map[(str(item["type"]), str(item["id"]))] = item

        characters = []
        for casting in payload.get("data") or []:
            if not isinstance(casting, dict):
                continue
            rels = casting.get("relationships") or {}
            person_ref = (rels.get("person") or {}).get("data") or {}
            char_ref = (rels.get("character") or {}).get("data") or {}
            person_obj = included_map.get((str(person_ref.get("type") or "people"), str(person_ref.get("id") or "")))
            char_obj = included_map.get((str(char_ref.get("type") or "characters"), str(char_ref.get("id") or "")))
            person_attrs = (person_obj or {}).get("attributes") or {}
            char_attrs = (char_obj or {}).get("attributes") or {}
            va_name = (person_attrs.get("name") or "").strip()
            if not va_name:
                continue
            char_name = (char_attrs.get("name") or char_attrs.get("canonicalName") or "").strip()
            characters.append(
                {
                    "character": char_name,
                    "character_image": _image_url(char_attrs.get("image")),
                    "va_id": None,
                    "va_name": va_name,
                    "va_image": _image_url(person_attrs.get("image")),
                }
            )
            if len(characters) >= _CAST_CAP:
                break

        _write_cache(cache_key, characters, _ttl_for_cast(is_finished=is_finished, is_empty=not characters))
        return {"characters": characters}

    task = _get_or_start_task(("kitsu_cast", cache_key), _do_fetch)
    return await asyncio.shield(task)

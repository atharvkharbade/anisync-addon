"""Read-only cross-tracker comparison service (MAL, AniList, Simkl, Kitsu)."""

from __future__ import annotations

import asyncio
import hashlib
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

from app.api import anilist as anilist_api
from app.api import kitsu as kitsu_api
from app.api import mal as mal_api
from app.api import simkl as simkl_api
from app.lib.log import get_logger
from app.services.db import db, id_cache_collection, users_collection
from app.services.db.kitsu_grants import get_kitsu_grant
from app.services.kitsu_user_auth import call_with_kitsu_token
from app.services.simkl_auth import call_with_simkl_token

logger = get_logger("catalog")

TRACKER_ORDER = ("mal", "anilist", "simkl", "kitsu")
TRACKER_LABELS = {
    "mal": "MyAnimeList",
    "anilist": "AniList",
    "simkl": "Simkl",
    "kitsu": "Kitsu",
}
COMPARE_SHORT_LABELS = {
    "mal": "MAL",
    "anilist": "AniList",
    "simkl": "Simkl",
    "kitsu": "Kitsu",
}
COMPARE_VIEWS = ("diff", "missing", "in_sync", "all")
COMPARE_CACHE_TTL_MINUTES = 10
COMPARE_PAGE_SIZE = 50
COMPARE_TITLE_LANGUAGES = (
    ("english", "English"),
    ("romaji", "Romaji"),
    ("japanese", "Japanese"),
)
_VALID_TITLE_LANGS = {k for k, _ in COMPARE_TITLE_LANGUAGES}
_COMPARE_CACHE_SCHEMA_VERSION = 2
_MAX_MAL_PAGES = 50
_MAX_AL_CHUNKS = 40

COMPARE_AL_QUERY = """
query ($userId: Int, $chunk: Int) {
  User(id: $userId) {
    mediaListOptions {
      scoreFormat
    }
  }
  MediaListCollection(userId: $userId, type: ANIME, chunk: $chunk) {
    hasNextChunk
    lists {
      name
      isCustomList
      status
      entries {
        id
        status
        score
        recommendationScore: score(format: POINT_10_DECIMAL)
        progress
        repeat
        media {
          id
          idMal
          episodes
          format
          title {
            userPreferred
            english
            romaji
            native
          }
        }
      }
    }
  }
}
"""

_CANONICAL_STATUS_MAPS = {
    "mal": {
        "watching": "watching",
        "completed": "completed",
        "on_hold": "on_hold",
        "dropped": "dropped",
        "plan_to_watch": "planning",
    },
    "anilist": {
        "CURRENT": "watching",
        "COMPLETED": "completed",
        "PAUSED": "on_hold",
        "DROPPED": "dropped",
        "PLANNING": "planning",
        "REPEATING": "rewatching",
    },
    "kitsu": {
        "current": "watching",
        "completed": "completed",
        "on_hold": "on_hold",
        "dropped": "dropped",
        "planned": "planning",
    },
    "simkl": {
        "watching": "watching",
        "completed": "completed",
        "hold": "on_hold",
        "dropped": "dropped",
        "notinteresting": "dropped",
        "plantowatch": "planning",
    },
}


@dataclass(frozen=True)
class TrackerEntry:
    tracker: str
    title: str
    mal_id: str | None
    anilist_id: str | None
    kitsu_id: str | None
    simkl_id: str | None
    raw_status: str
    canonical_status: str
    is_rewatching: bool
    progress: int
    score_10: float | None
    score_display: str
    title_en: str | None = None
    title_romaji: str | None = None
    title_ja: str | None = None
    episodes: int | None = None
    media_format: str | None = None


@dataclass
class TrackerReadResult:
    tracker: str
    entries: list[TrackerEntry]
    complete: bool


def _now_naive_utc() -> datetime:
    return datetime.now(UTC).replace(tzinfo=None)


def _as_naive_utc(value) -> datetime | None:
    if not isinstance(value, datetime):
        return None
    if value.tzinfo is not None:
        return value.astimezone(UTC).replace(tzinfo=None)
    return value


def _fmt_num(val: float | int) -> str:
    num = float(val)
    if num.is_integer():
        return str(int(num))
    return f"{num:.1f}".rstrip("0").rstrip(".")


def _clean_id(val) -> str | None:
    if val in (None, "", 0):
        return None
    s = str(val).strip()
    return s if s.isascii() and s.isdigit() and int(s) > 0 else None


def _clean_title(val) -> str | None:
    if not isinstance(val, str):
        return None
    s = val.strip()
    return s or None


def _clean_pos_int(val) -> int | None:
    if val in (None, "", 0, False):
        return None
    try:
        n = int(val)
    except (TypeError, ValueError):
        return None
    return n if n > 0 else None


_FORMAT_LABELS = {
    "tv": "TV",
    "tv_short": "TV Short",
    "movie": "Movie",
    "special": "Special",
    "tv_special": "TV Special",
    "ova": "OVA",
    "ona": "ONA",
    "music": "Music",
    "cm": "CM",
    "pv": "PV",
}


def _fmt_media_type(val) -> str | None:
    if not isinstance(val, str):
        return None
    key = val.strip().lower().replace(" ", "_")
    if not key or key == "unknown":
        return None
    return _FORMAT_LABELS.get(key) or key.replace("_", " ").title()


def normalize_title_lang(val: str | None) -> str:
    """Normalize a requested title language to english, romaji, or japanese."""
    if not isinstance(val, str):
        return "english"
    cleaned = val.strip().lower()
    return cleaned if cleaned in _VALID_TITLE_LANGS else "english"


def _account_key(user: dict, tracker: str, kitsu_grant: dict | None = None) -> str:
    if tracker == "mal":
        if user.get("mal_id"):
            return f"mal:{user['mal_id']}"
        tok = user.get("mal_access_token") or ""
        return f"mal_tok:{hashlib.sha256(tok.encode()).hexdigest()[:16]}" if tok else ""
    if tracker == "anilist":
        if user.get("anilist_id"):
            return f"al:{user['anilist_id']}"
        tok = user.get("anilist_token") or ""
        return f"al_tok:{hashlib.sha256(tok.encode()).hexdigest()[:16]}" if tok else ""
    if tracker == "simkl":
        if user.get("simkl_id"):
            return f"simkl:{user['simkl_id']}"
        tok = user.get("simkl_access_token") or ""
        return f"simkl_tok:{hashlib.sha256(tok.encode()).hexdigest()[:16]}" if tok else ""
    if tracker == "kitsu":
        link_id = (kitsu_grant or {}).get("link_id") or user.get("kitsu_link_id") or ""
        return f"kitsu:{link_id}" if link_id else ""
    return ""


def _connected_trackers(user: dict, kitsu_grant: dict | None) -> dict[str, str]:
    connected: dict[str, str] = {}
    if user.get("mal_access_token") and not user.get("mal_token_expired"):
        connected["mal"] = _account_key(user, "mal")
    if user.get("anilist_token") and not user.get("anilist_token_expired"):
        connected["anilist"] = _account_key(user, "anilist")
    if user.get("simkl_access_token") and not user.get("simkl_token_expired"):
        connected["simkl"] = _account_key(user, "simkl")
    if kitsu_grant and not kitsu_grant.get("token_expired"):
        k_key = _account_key(user, "kitsu", kitsu_grant)
        if k_key:
            connected["kitsu"] = k_key
    return connected


def count_connected_trackers(user: dict, kitsu_grant: dict | None = None) -> int:
    """Count trackers currently connected and not expired for this user."""
    if not user or user.get("is_guest"):
        return 0
    return len(_connected_trackers(user, kitsu_grant))


def _account_still_matches(uid: str, tracker: str, expected_key: str) -> bool:
    if not expected_key:
        return False
    try:
        fresh_user = users_collection.find_one({"uid": uid})
    except Exception:
        return False
    if not fresh_user:
        return False
    fresh_grant = get_kitsu_grant(fresh_user, {"link_id": 1, "token_expired": 1}) if tracker == "kitsu" else None
    current_connected = _connected_trackers(fresh_user, fresh_grant)
    return current_connected.get(tracker) == expected_key


def _anilist_score(raw, rec_score, score_format: str) -> tuple[float | None, str]:
    if raw is None:
        return None, "Unrated"
    try:
        raw_num = float(raw)
    except (TypeError, ValueError):
        return None, "Unrated"
    if raw_num <= 0:
        return None, "Unrated"

    val10: float
    if rec_score is not None:
        try:
            rec_num = float(rec_score)
            val10 = round(rec_num, 1) if rec_num > 0 else round(raw_num, 1)
        except (TypeError, ValueError):
            val10 = round(raw_num, 1)
    elif score_format == "POINT_100":
        val10 = round(raw_num / 10.0, 1)
    elif score_format == "POINT_5":
        val10 = round(raw_num * 2.0, 1)
    elif score_format == "POINT_3":
        val10 = round(raw_num * 10.0 / 3.0, 1)
    else:
        val10 = round(raw_num, 1)

    if score_format in ("POINT_10", "POINT_10_DECIMAL"):
        return val10, _fmt_num(raw_num)
    if score_format == "POINT_5":
        return val10, f"{_fmt_num(raw_num)}/5 ({_fmt_num(val10)})"
    if score_format == "POINT_3":
        return val10, f"{_fmt_num(raw_num)}/3 ({_fmt_num(val10)})"
    return val10, f"{_fmt_num(raw_num)} ({_fmt_num(val10)})"


def _kitsu_score(rating_twenty) -> tuple[float | None, str]:
    if rating_twenty is None:
        return None, "Unrated"
    try:
        raw = float(rating_twenty)
    except (TypeError, ValueError):
        return None, "Unrated"
    if raw <= 0:
        return None, "Unrated"
    val10 = round(raw / 2.0, 1)
    return val10, f"{_fmt_num(raw)} ({_fmt_num(val10)})"


def _ten_point_score(raw) -> tuple[float | None, str]:
    if raw is None:
        return None, "Unrated"
    try:
        val = float(raw)
    except (TypeError, ValueError):
        return None, "Unrated"
    if val <= 0:
        return None, "Unrated"
    val10 = round(val, 1)
    return val10, _fmt_num(val10)


def _normalize_mal_row(row: dict) -> TrackerEntry | None:
    node = row.get("node")
    if not isinstance(node, dict) or not node.get("id"):
        return None
    mal_id = _clean_id(node.get("id"))
    if not mal_id:
        return None
    alt = node.get("alternative_titles") if isinstance(node.get("alternative_titles"), dict) else {}
    title_en = _clean_title(alt.get("en"))
    title_romaji = _clean_title(node.get("title"))
    title_ja = _clean_title(alt.get("ja"))
    title = title_en or title_romaji or title_ja or f"MAL #{mal_id}"
    st = row.get("list_status") or row.get("my_list_status") or {}
    if not isinstance(st, dict):
        st = {}
    is_rewatch = bool(st.get("is_rewatching"))
    raw_st = str(st.get("status") or "plan_to_watch").lower()
    raw_display = "rewatching" if is_rewatch else raw_st
    canonical = "rewatching" if is_rewatch else _CANONICAL_STATUS_MAPS["mal"].get(raw_st, raw_st)
    progress = int(st.get("num_episodes_watched") or 0)
    score_10, score_display = _ten_point_score(st.get("score"))
    return TrackerEntry(
        tracker="mal",
        title=title,
        mal_id=mal_id,
        anilist_id=None,
        kitsu_id=None,
        simkl_id=None,
        raw_status=raw_display,
        canonical_status=canonical,
        is_rewatching=is_rewatch,
        progress=progress,
        score_10=score_10,
        score_display=score_display,
        title_en=title_en,
        title_romaji=title_romaji,
        title_ja=title_ja,
        episodes=_clean_pos_int(node.get("num_episodes")),
        media_format=_fmt_media_type(node.get("media_type")),
    )


def _normalize_anilist_entry(entry: dict, score_format: str) -> TrackerEntry | None:
    media = entry.get("media")
    if not isinstance(media, dict) or not media.get("id"):
        return None
    al_id = _clean_id(media.get("id"))
    if not al_id:
        return None
    mal_id = _clean_id(media.get("idMal"))
    title_obj = media.get("title") if isinstance(media.get("title"), dict) else {}
    title_en = _clean_title(title_obj.get("english"))
    title_pref = _clean_title(title_obj.get("userPreferred"))
    title_romaji = _clean_title(title_obj.get("romaji")) or title_pref
    title_ja = _clean_title(title_obj.get("native"))
    title = title_en or title_pref or title_romaji or title_ja or f"AniList #{al_id}"
    raw_st = str(entry.get("status") or "PLANNING").upper()
    is_rewatch = raw_st == "REPEATING"
    raw_display = "rewatching" if is_rewatch else raw_st
    canonical = "rewatching" if is_rewatch else _CANONICAL_STATUS_MAPS["anilist"].get(raw_st, raw_st.lower())
    progress = int(entry.get("progress") or 0)
    score_10, score_display = _anilist_score(entry.get("score"), entry.get("recommendationScore"), score_format)
    return TrackerEntry(
        tracker="anilist",
        title=title,
        mal_id=mal_id,
        anilist_id=al_id,
        kitsu_id=None,
        simkl_id=None,
        raw_status=raw_display,
        canonical_status=canonical,
        is_rewatching=is_rewatch,
        progress=progress,
        score_10=score_10,
        score_display=score_display,
        title_en=title_en,
        title_romaji=title_romaji,
        title_ja=title_ja,
        episodes=_clean_pos_int(media.get("episodes")),
        media_format=_fmt_media_type(media.get("format")),
    )


def _normalize_kitsu_entry(entry: dict) -> TrackerEntry | None:
    kitsu_id = _clean_id(entry.get("kitsu_id"))
    if not kitsu_id:
        return None
    anime = entry.get("anime") if isinstance(entry.get("anime"), dict) else {}
    titles = anime.get("titles") if isinstance(anime.get("titles"), dict) else {}
    title_en = _clean_title(titles.get("en")) or _clean_title(titles.get("en_us"))
    canonical_title = _clean_title(anime.get("canonicalTitle"))
    title_romaji = _clean_title(titles.get("en_jp")) or canonical_title
    title_ja = _clean_title(titles.get("ja_jp"))
    title = title_en or canonical_title or title_romaji or title_ja or f"Kitsu #{kitsu_id}"
    is_rewatch = bool(entry.get("reconsuming"))
    raw_st = str(entry.get("status") or "planned").lower()
    raw_display = "rewatching" if is_rewatch else raw_st
    canonical = "rewatching" if is_rewatch else _CANONICAL_STATUS_MAPS["kitsu"].get(raw_st, raw_st)
    progress = int(entry.get("progress") or 0)
    score_10, score_display = _kitsu_score(entry.get("ratingTwenty"))
    return TrackerEntry(
        tracker="kitsu",
        title=title,
        mal_id=None,
        anilist_id=None,
        kitsu_id=kitsu_id,
        simkl_id=None,
        raw_status=raw_display,
        canonical_status=canonical,
        is_rewatching=is_rewatch,
        progress=progress,
        score_10=score_10,
        score_display=score_display,
        title_en=title_en,
        title_romaji=title_romaji,
        title_ja=title_ja,
        episodes=_clean_pos_int(anime.get("episodeCount")),
        media_format=_fmt_media_type(anime.get("subtype")),
    )


def _normalize_simkl_entry(item: dict) -> TrackerEntry | None:
    if not isinstance(item, dict):
        return None
    show = item.get("show") if isinstance(item.get("show"), dict) else {}
    ids = show.get("ids") if isinstance(show.get("ids"), dict) else {}
    simkl_id = _clean_id(ids.get("simkl"))
    mal_id = _clean_id(ids.get("mal"))
    al_id = _clean_id(ids.get("anilist"))
    kitsu_id = _clean_id(ids.get("kitsu"))
    if not any((simkl_id, mal_id, al_id, kitsu_id)):
        return None
    show_title = _clean_title(show.get("title"))
    title_en = _clean_title(show.get("en_title")) or show_title
    title = show_title or title_en or f"Simkl #{simkl_id or mal_id or al_id or kitsu_id}"
    raw_st = simkl_api.normalize_simkl_status(str(item.get("status") or item.get("list") or "plantowatch").lower())
    canonical = _CANONICAL_STATUS_MAPS["simkl"].get(raw_st, raw_st)
    progress = int(item.get("watched_episodes_count") or item.get("episodes_watched") or item.get("progress") or 0)
    rating = item.get("user_rating") if "user_rating" in item else item.get("rating")
    score_10, score_display = _ten_point_score(rating)
    return TrackerEntry(
        tracker="simkl",
        title=title,
        mal_id=mal_id,
        anilist_id=al_id,
        kitsu_id=kitsu_id,
        simkl_id=simkl_id,
        raw_status=raw_st,
        canonical_status=canonical,
        is_rewatching=False,
        progress=progress,
        score_10=score_10,
        score_display=score_display,
        title_en=title_en,
        title_romaji=show_title,
        title_ja=None,
        episodes=_clean_pos_int(show.get("total_episodes")),
        media_format=_fmt_media_type(show.get("anime_type")),
    )


def _decode_row(normalizer, *args) -> TrackerEntry | None:
    """Decode one tracker row; a malformed row gives None instead of failing the whole read."""
    try:
        return normalizer(*args)
    except (TypeError, ValueError, AttributeError, OverflowError):
        return None


async def _fetch_mal_complete(token: str) -> TrackerReadResult:
    entries: list[TrackerEntry] = []
    offset = 0
    bad_rows = False
    try:
        for _ in range(_MAX_MAL_PAGES):
            try:
                res = await mal_api.get_user_anime_list(
                    token, status="", limit=500, offset=offset, fields=mal_api.COMPARE_LIST_FIELDS
                )
            except TypeError:
                res = await mal_api.get_user_anime_list(token, status="", limit=500, offset=offset)
            if not isinstance(res, dict) or not isinstance(res.get("data"), list):
                return TrackerReadResult("mal", entries, complete=False)
            paging = res.get("paging")
            if paging is not None and not isinstance(paging, dict):
                return TrackerReadResult("mal", entries, complete=False)
            rows = res["data"]
            for row in rows:
                norm = _decode_row(_normalize_mal_row, row) if isinstance(row, dict) else None
                if norm is None:
                    # Skip it, keep the valid rows, and report the list as incomplete.
                    bad_rows = True
                    continue
                entries.append(norm)
            if not isinstance(paging, dict) or not paging.get("next") or not rows:
                return TrackerReadResult("mal", entries, complete=not bad_rows)
            offset += len(rows)
        return TrackerReadResult("mal", entries, complete=False)
    except Exception as exc:
        logger.warning("Compare MAL read failed: %s", type(exc).__name__)
        return TrackerReadResult("mal", entries, complete=False)


async def _fetch_anilist_complete(user: dict, token: str) -> TrackerReadResult:
    entries: list[TrackerEntry] = []
    seen_media: set[str] = set()
    bad_rows = False
    score_format: str | None = None
    al_uid = user.get("anilist_id")
    try:
        if not al_uid:
            viewer = await anilist_api.get_viewer(token)
            al_uid = viewer.get("id") if isinstance(viewer, dict) else None
            score_format = ((viewer.get("mediaListOptions") or {}).get("scoreFormat")) if isinstance(viewer, dict) else None
        if not al_uid:
            return TrackerReadResult("anilist", [], complete=False)

        for chunk in range(1, _MAX_AL_CHUNKS + 1):
            data = await anilist_api._gql(token, COMPARE_AL_QUERY, {"userId": int(al_uid), "chunk": chunk})
            if not isinstance(data, dict) or data.get("errors"):
                return TrackerReadResult("anilist", entries, complete=False)
            data_body = data.get("data")
            mlc = data_body.get("MediaListCollection") if isinstance(data_body, dict) else None
            if not isinstance(mlc, dict) or not isinstance(mlc.get("lists"), list):
                return TrackerReadResult("anilist", entries, complete=False)

            if score_format is None and isinstance(data_body, dict):
                user_node = data_body.get("User") or data_body.get("Viewer") or {}
                if isinstance(user_node, dict):
                    score_format = (user_node.get("mediaListOptions") or {}).get("scoreFormat")
                if score_format is None and chunk == 1:
                    try:
                        viewer = await anilist_api.get_viewer(token)
                        if isinstance(viewer, dict):
                            score_format = (viewer.get("mediaListOptions") or {}).get("scoreFormat")
                    except Exception:
                        pass
            effective_format = score_format or "POINT_10"

            lists = mlc["lists"]
            if any(not isinstance(lst, dict) for lst in lists):
                bad_rows = True
                lists = [lst for lst in lists if isinstance(lst, dict)]
            ordered_lists = [lst for lst in lists if not lst.get("isCustomList")] + [
                lst for lst in lists if lst.get("isCustomList")
            ]
            for lst in ordered_lists:
                raw_entries = lst.get("entries")
                if not isinstance(raw_entries, list):
                    bad_rows = True
                    continue
                for raw_entry in raw_entries:
                    norm = (
                        _decode_row(_normalize_anilist_entry, raw_entry, effective_format)
                        if isinstance(raw_entry, dict)
                        else None
                    )
                    if norm is None or not norm.anilist_id:
                        bad_rows = True
                        continue
                    if norm.anilist_id not in seen_media:
                        seen_media.add(norm.anilist_id)
                        entries.append(norm)

            if not mlc.get("hasNextChunk"):
                return TrackerReadResult("anilist", entries, complete=not bad_rows)
        return TrackerReadResult("anilist", entries, complete=False)
    except Exception as exc:
        logger.warning("Compare AniList read failed: %s", type(exc).__name__)
        return TrackerReadResult("anilist", entries, complete=False)


async def _fetch_simkl_complete(uid: str, token: str) -> TrackerReadResult:
    try:
        async def _read(access_token: str):
            response = await simkl_api._request(
                "GET", "/sync/all-items/anime", token=access_token, params={"extended": "full"}
            )
            # Raise inside the callback so call_with_simkl_token can refresh and retry.
            simkl_api._raise_for_status(response, access_token)
            return response

        resp = await call_with_simkl_token(uid, _read, token_hint=token)
        data = resp.json()
        if data == {}:
            return TrackerReadResult("simkl", [], complete=True)
        if not isinstance(data, dict) or not isinstance(data.get("anime"), list):
            return TrackerReadResult("simkl", [], complete=False)

        raw_items = simkl_api.normalize_anime_list(data["anime"])
        entries = []
        bad_rows = False
        for item in raw_items:
            norm = _decode_row(_normalize_simkl_entry, item)
            if norm is None:
                # An undecodable row could hide a title: skip it and report the list as incomplete.
                bad_rows = True
                continue
            entries.append(norm)

        # Mark partial when Simkl pagination / truncation headers indicate the response was capped
        headers = {str(k).lower(): str(v) for k, v in (resp.headers or {}).items()}
        page_count = headers.get("x-pagination-page-count")
        item_count = headers.get("x-pagination-total-count") or headers.get("x-pagination-item-count")
        truncated = headers.get("x-simkl-truncated") == "1"
        if page_count and page_count.isdigit() and int(page_count) > 1:
            truncated = True
        if item_count and item_count.isdigit() and int(item_count) > len(data["anime"]):
            truncated = True

        return TrackerReadResult("simkl", entries, complete=not truncated and not bad_rows)
    except Exception as exc:
        logger.warning("Compare Simkl read failed: %s", type(exc).__name__)
        return TrackerReadResult("simkl", [], complete=False)


async def _fetch_kitsu_complete(user: dict, uid: str, link_id: str) -> TrackerReadResult:
    try:
        kitsu_uid = str(user.get("kitsu_user_id") or "")
        if not kitsu_uid:
            return TrackerReadResult("kitsu", [], complete=False)
        library = await call_with_kitsu_token(
            uid,
            lambda access_token: kitsu_api.get_library(access_token, kitsu_uid, status=None),
            link_id=link_id,
        )
        entries = []
        bad_rows = False
        for row in library.entries or []:
            norm = _decode_row(_normalize_kitsu_entry, row) if isinstance(row, dict) else None
            if norm is None:
                bad_rows = True
                continue
            entries.append(norm)
        return TrackerReadResult("kitsu", entries, complete=bool(library.complete) and not bad_rows)
    except Exception as exc:
        logger.warning("Compare Kitsu read failed: %s", type(exc).__name__)
        return TrackerReadResult("kitsu", [], complete=False)


def _deserialize_entry(raw: dict) -> TrackerEntry:
    return TrackerEntry(
        tracker=raw["tracker"],
        title=raw["title"],
        mal_id=raw.get("mal_id"),
        anilist_id=raw.get("anilist_id"),
        kitsu_id=raw.get("kitsu_id"),
        simkl_id=raw.get("simkl_id"),
        raw_status=raw["raw_status"],
        canonical_status=raw["canonical_status"],
        is_rewatching=bool(raw.get("is_rewatching")),
        progress=int(raw.get("progress") or 0),
        score_10=raw.get("score_10"),
        score_display=raw.get("score_display") or "Unrated",
        title_en=raw.get("title_en"),
        title_romaji=raw.get("title_romaji"),
        title_ja=raw.get("title_ja"),
        episodes=raw.get("episodes"),
        media_format=raw.get("media_format"),
    )


def _serialize_entry(entry: TrackerEntry) -> dict:
    return {
        "tracker": entry.tracker,
        "title": entry.title,
        "mal_id": entry.mal_id,
        "anilist_id": entry.anilist_id,
        "kitsu_id": entry.kitsu_id,
        "simkl_id": entry.simkl_id,
        "raw_status": entry.raw_status,
        "canonical_status": entry.canonical_status,
        "is_rewatching": entry.is_rewatching,
        "progress": entry.progress,
        "score_10": entry.score_10,
        "score_display": entry.score_display,
        "title_en": entry.title_en,
        "title_romaji": entry.title_romaji,
        "title_ja": entry.title_ja,
        "episodes": entry.episodes,
        "media_format": entry.media_format,
    }


async def _read_tracker_with_cache(
    user: dict,
    tracker: str,
    account_key: str,
    kitsu_grant: dict | None,
    *,
    bypass_cache: bool = False,
) -> TrackerReadResult:
    uid = str(user["uid"])
    cache_key = f"{uid}:{tracker}:{account_key}"
    now = _now_naive_utc()
    col = db.get_collection("tracker_compare_cache")
    if not bypass_cache:
        try:
            cached = col.find_one({"key": cache_key, "uid": uid, "tracker": tracker, "account_key": account_key})
            expiry = _as_naive_utc(cached.get("expires_at")) if cached else None
            if (
                cached
                and cached.get("schema_version") == _COMPARE_CACHE_SCHEMA_VERSION
                and expiry
                and expiry > now
                and isinstance(cached.get("entries"), list)
            ):
                if not _account_still_matches(uid, tracker, account_key):
                    return TrackerReadResult(tracker, [], complete=False)
                return TrackerReadResult(tracker, [_deserialize_entry(item) for item in cached["entries"]], complete=True)
        except Exception as exc:
            logger.warning("Failed to read tracker_compare_cache: %s", type(exc).__name__)

    if tracker == "mal":
        from app.services.db import get_or_refresh_mal_token

        mal_token = await get_or_refresh_mal_token(uid)
        if not mal_token:
            return TrackerReadResult(tracker, [], complete=False)
        res = await _fetch_mal_complete(mal_token)
    elif tracker == "anilist":
        res = await _fetch_anilist_complete(user, user["anilist_token"])
    elif tracker == "simkl":
        res = await _fetch_simkl_complete(uid, user["simkl_access_token"])
    elif tracker == "kitsu":
        link_id = str((kitsu_grant or {}).get("link_id") or user.get("kitsu_link_id") or "")
        res = await _fetch_kitsu_complete(user, uid, link_id)
    else:
        return TrackerReadResult(tracker, [], complete=False)

    # Discard any in-flight result if the user relinked or disconnected the account mid-read
    if not _account_still_matches(uid, tracker, account_key):
        return TrackerReadResult(tracker, [], complete=False)

    if res.complete:
        try:
            col.update_one(
                {"key": cache_key},
                {
                    "$set": {
                        "key": cache_key,
                        "uid": uid,
                        "tracker": tracker,
                        "account_key": account_key,
                        "schema_version": _COMPARE_CACHE_SCHEMA_VERSION,
                        "entries": [_serialize_entry(item) for item in res.entries],
                        "fetched_at": now,
                        "expires_at": now + timedelta(minutes=COMPARE_CACHE_TTL_MINUTES),
                    }
                },
                upsert=True,
            )
        except Exception as exc:
            logger.warning("Failed to write tracker_compare_cache: %s", type(exc).__name__)
    return res


def _resolve_cross_ids(all_entries: list[TrackerEntry]) -> tuple[dict[str, dict[str, str]], dict[str, str]]:
    """Bulk resolve mal_id and anilist_id via Fribb and id_cache."""
    need_al: set[str] = set()
    need_kitsu: set[str] = set()
    need_simkl: set[str] = set()
    for entry in all_entries:
        if entry.anilist_id and not entry.mal_id:
            need_al.add(entry.anilist_id)
        if entry.kitsu_id and not (entry.mal_id and entry.anilist_id):
            need_kitsu.add(entry.kitsu_id)
        if entry.simkl_id and not entry.mal_id:
            need_simkl.add(entry.simkl_id)

    clauses = []
    if need_al:
        clauses.append({"anilist_id": {"$in": list(need_al) + [int(x) for x in need_al]}})
    if need_kitsu:
        clauses.append({"kitsu_id": {"$in": list(need_kitsu) + [int(x) for x in need_kitsu]}})
    if need_simkl:
        clauses.append({"simkl_id": {"$in": list(need_simkl) + [int(x) for x in need_simkl]}})

    by_al: dict[str, dict[str, str]] = {}
    by_kitsu: dict[str, dict[str, str]] = {}
    by_simkl: dict[str, dict[str, str]] = {}
    # Entries that carry both ids (AniList idMal, MAL rows resolved upstream) are the most
    # direct AniList-to-MAL aliases; seed them first so mapping tables can't split a row.
    for entry in all_entries:
        if entry.anilist_id and entry.mal_id and entry.anilist_id not in by_al:
            by_al[entry.anilist_id] = {"mal_id": entry.mal_id, "anilist_id": entry.anilist_id}

    if clauses:
        for source in (id_cache_collection, db.fribb_mappings):
            try:
                for doc in source.find({"$or": clauses}):
                    if not isinstance(doc, dict):
                        continue
                    mal_id = _clean_id(doc.get("mal_id"))
                    al_id = _clean_id(doc.get("anilist_id"))
                    k_id = _clean_id(doc.get("kitsu_id"))
                    s_id = _clean_id(doc.get("simkl_id"))
                    payload = {k: v for k, v in (("mal_id", mal_id), ("anilist_id", al_id)) if v}
                    if not payload:
                        continue
                    # A partial row (say Kitsu -> AniList only) must not hide a later, fuller one:
                    # add the missing ids, keeping any already found.
                    for target, key in ((by_al, al_id), (by_kitsu, k_id), (by_simkl, s_id)):
                        if key:
                            existing = target.setdefault(key, {})
                            for name, value in payload.items():
                                existing.setdefault(name, value)
            except Exception as exc:
                logger.warning("Failed cross-ID lookup during compare: %s", type(exc).__name__)

    return {"anilist": by_al, "kitsu": by_kitsu, "simkl": by_simkl}, {}


def _canonical_row_key(entry: TrackerEntry, maps: dict[str, dict[str, dict[str, str]]]) -> str:
    mal_id = entry.mal_id
    al_id = entry.anilist_id
    if not mal_id and al_id:
        mal_id = (maps["anilist"].get(al_id) or {}).get("mal_id")
    if not mal_id and entry.kitsu_id:
        k_map = maps["kitsu"].get(entry.kitsu_id) or {}
        mal_id = k_map.get("mal_id")
        al_id = al_id or k_map.get("anilist_id")
    if not mal_id and entry.simkl_id:
        s_map = maps["simkl"].get(entry.simkl_id) or {}
        mal_id = s_map.get("mal_id")
        al_id = al_id or s_map.get("anilist_id")
    if not mal_id and al_id:
        mal_id = (maps["anilist"].get(al_id) or {}).get("mal_id")

    if mal_id:
        return f"mal:{mal_id}"
    if al_id:
        return f"anilist:{al_id}"
    if entry.kitsu_id:
        return f"kitsu:{entry.kitsu_id}"
    if entry.simkl_id:
        return f"simkl:{entry.simkl_id}"
    return f"title:{entry.title.lower()}"


def _entries_disagree(a: TrackerEntry, b: TrackerEntry) -> bool:
    if (a.score_10 is None) != (b.score_10 is None):
        return True
    if a.score_10 is not None and b.score_10 is not None and round(a.score_10, 1) != round(b.score_10, 1):
        return True

    if (a.tracker == "simkl" and b.is_rewatching) or (b.tracker == "simkl" and a.is_rewatching):
        eff_a = "completed" if a.is_rewatching else a.canonical_status
        eff_b = "completed" if b.is_rewatching else b.canonical_status
        return eff_a != eff_b

    return a.canonical_status != b.canonical_status or a.progress != b.progress


def _row_diff_flags(row_entries: dict[str, TrackerEntry], complete_trackers: set[str]) -> dict[str, bool]:
    missing = any(t not in row_entries for t in complete_trackers)
    status_diff = False
    progress_diff = False
    score_diff = False
    present = list(row_entries.values())
    for idx in range(len(present)):
        a = present[idx]
        for jdx in range(idx + 1, len(present)):
            b = present[jdx]
            if (a.score_10 is None) != (b.score_10 is None):
                score_diff = True
            elif a.score_10 is not None and b.score_10 is not None and round(a.score_10, 1) != round(b.score_10, 1):
                score_diff = True

            if (a.tracker == "simkl" and b.is_rewatching) or (b.tracker == "simkl" and a.is_rewatching):
                eff_a = "completed" if a.is_rewatching else a.canonical_status
                eff_b = "completed" if b.is_rewatching else b.canonical_status
                if eff_a != eff_b:
                    status_diff = True
            else:
                if a.canonical_status != b.canonical_status:
                    status_diff = True
                if a.progress != b.progress:
                    progress_diff = True
    return {
        "status": status_diff,
        "progress": progress_diff,
        "score": score_diff,
        "missing": missing,
    }


def _row_has_difference(row_entries: dict[str, TrackerEntry], complete_trackers: set[str]) -> bool:
    """Return True if 2+ present entries disagree on status, progress, or score."""
    present = list(row_entries.values())
    for idx in range(len(present)):
        for jdx in range(idx + 1, len(present)):
            if _entries_disagree(present[idx], present[jdx]):
                return True
    return False


def _pick_row_title(row_entries: dict[str, TrackerEntry], title_lang: str) -> str:
    """Select display title in the requested language across connected trackers."""
    if title_lang == "romaji":
        attrs = ("title_romaji", "title_en", "title_ja", "title")
    elif title_lang == "japanese":
        attrs = ("title_ja", "title_romaji", "title_en", "title")
    else:
        attrs = ("title_en", "title_romaji", "title_ja", "title")
    for attr in attrs:
        for t in TRACKER_ORDER:
            entry = row_entries.get(t)
            if entry:
                val = getattr(entry, attr, None)
                if val:
                    return val
    return ""


def _pick_row_meta(row_entries: dict[str, TrackerEntry]) -> tuple[int | None, str | None]:
    """Return representative episode total and format for the row."""
    episodes = None
    media_format = None
    for t in ("anilist", "mal", "kitsu", "simkl"):
        entry = row_entries.get(t)
        if not entry:
            continue
        if episodes is None and entry.episodes:
            episodes = entry.episodes
        if media_format is None and entry.media_format:
            media_format = entry.media_format
        if episodes is not None and media_format is not None:
            break
    return episodes, media_format


def _row_search_text(row_entries: dict[str, TrackerEntry]) -> str:
    """Collect lowercase variants across all trackers/languages so search works in any language."""
    variants: list[str] = []
    seen: set[str] = set()
    for t in TRACKER_ORDER:
        entry = row_entries.get(t)
        if not entry:
            continue
        for candidate in (entry.title, entry.title_en, entry.title_romaji, entry.title_ja):
            if candidate:
                low = candidate.casefold()
                if low not in seen:
                    seen.add(low)
                    variants.append(low)
    return " | ".join(variants)


def _parse_compare_trackers(compare: str, active_trackers: list[str]) -> tuple[list[str], str]:
    """Resolve requested tracker subset (at least 2 connected trackers) or return all."""
    raw = (compare or "").strip().lower()
    if raw:
        chosen_set = {part.strip() for part in raw.split(",") if part.strip() in active_trackers}
        selected = [t for t in active_trackers if t in chosen_set]
        if 2 <= len(selected) < len(active_trackers):
            return selected, ",".join(selected)
    return list(active_trackers), ""


def _build_compare_options(active_trackers: list[str]) -> list[tuple[str, str]]:
    """Build meaningful tracker comparison scopes when 3+ trackers are connected."""
    if len(active_trackers) < 3:
        return []
    options = [("", "All trackers")]
    for idx in range(len(active_trackers)):
        a = active_trackers[idx]
        for jdx in range(idx + 1, len(active_trackers)):
            b = active_trackers[jdx]
            options.append((f"{a},{b}", f"{COMPARE_SHORT_LABELS[a]} vs {COMPARE_SHORT_LABELS[b]}"))
    return options


def _resolve_view(view: str | None, only_diff: bool) -> str:
    if isinstance(view, str):
        cleaned = view.strip().lower()
        if cleaned in COMPARE_VIEWS:
            return cleaned
    return "diff" if only_diff else "all"


async def build_tracker_comparison(
    user: dict,
    *,
    only_diff: bool = True,
    tracker_filter: str = "",
    compare: str = "",
    view: str | None = None,
    page: int = 1,
    title_lang: str | None = None,
    search_query: str = "",
    refresh: bool = False,
) -> dict:
    """Build the read-only tracker comparison view model."""
    kitsu_grant = get_kitsu_grant(user, {"link_id": 1, "token_expired": 1})
    connected_map = _connected_trackers(user, kitsu_grant)
    active_trackers = [t for t in TRACKER_ORDER if t in connected_map]
    selected_trackers, compare_value = _parse_compare_trackers(compare, active_trackers)
    compare_options = _build_compare_options(active_trackers)
    resolved_view = _resolve_view(view, only_diff)
    resolved_lang = normalize_title_lang(title_lang if title_lang is not None else user.get("title_language"))
    cleaned_query = search_query.strip()
    query_cf = cleaned_query.casefold()

    async def _read_one(t: str):
        if refresh:
            return await _read_tracker_with_cache(user, t, connected_map[t], kitsu_grant, bypass_cache=True)
        return await _read_tracker_with_cache(user, t, connected_map[t], kitsu_grant)

    results = await asyncio.gather(*(_read_one(t) for t in active_trackers))
    # A tracker can be relinked while the slower reads finish; drop any result whose
    # account changed since it was read, so the page never shows the old account's list.
    uid = str(user["uid"])
    results = [
        res if _account_still_matches(uid, res.tracker, connected_map[res.tracker])
        else TrackerReadResult(res.tracker, [], complete=False)
        for res in results
    ]
    complete_trackers = {res.tracker for res in results if res.complete}
    incomplete_trackers = [res.tracker for res in results if not res.complete]

    all_entries = [entry for res in results for entry in res.entries]
    maps, _ = _resolve_cross_ids(all_entries)

    rows_by_key: dict[str, dict[str, TrackerEntry]] = {}
    for res in results:
        for entry in res.entries:
            rk = _canonical_row_key(entry, maps)
            rows_by_key.setdefault(rk, {}).setdefault(entry.tracker, entry)

    selected_set = set(selected_trackers)
    selected_complete = complete_trackers & selected_set
    valid_tracker_filter = tracker_filter if tracker_filter in selected_set else ""

    total_all_rows = 0
    diff_count = 0
    missing_count = 0
    in_sync_count = 0
    all_rows = []
    for rk, row_entries in rows_by_key.items():
        scoped_entries = {t: row_entries[t] for t in selected_trackers if t in row_entries}
        if not scoped_entries:
            continue
        if valid_tracker_filter and valid_tracker_filter not in scoped_entries:
            continue
        diff_flags = _row_diff_flags(scoped_entries, selected_complete)
        has_conflict = diff_flags["status"] or diff_flags["progress"] or diff_flags["score"]
        has_missing_only = diff_flags["missing"] and not has_conflict
        is_in_sync = not has_conflict and not diff_flags["missing"]

        total_all_rows += 1
        if has_conflict:
            diff_count += 1
        elif has_missing_only:
            missing_count += 1
        else:
            in_sync_count += 1

        if resolved_view == "diff" and not has_conflict:
            continue
        if resolved_view == "missing" and not has_missing_only:
            continue
        if resolved_view == "in_sync" and not is_in_sync:
            continue

        title = _pick_row_title(scoped_entries, resolved_lang)
        search_text = _row_search_text(scoped_entries)
        if query_cf and query_cf not in search_text:
            continue
        episodes, media_format = _pick_row_meta(scoped_entries)
        all_rows.append(
            {
                "key": rk,
                "title": title,
                "search_text": search_text,
                "episodes": episodes,
                "media_format": media_format,
                "entries": scoped_entries,
                "has_difference": has_conflict,
                "has_missing_only": has_missing_only,
                "is_in_sync": is_in_sync,
                "diff_flags": diff_flags,
            }
        )

    all_rows.sort(key=lambda r: (r["title"].casefold(), r["key"]))
    total_rows = len(all_rows)
    total_pages = max(1, (total_rows + COMPARE_PAGE_SIZE - 1) // COMPARE_PAGE_SIZE)
    current_page = max(1, min(total_pages, page))
    start = (current_page - 1) * COMPARE_PAGE_SIZE
    paged_rows = all_rows[start : start + COMPARE_PAGE_SIZE]

    return {
        "trackers": selected_trackers,
        "all_trackers": active_trackers,
        "tracker_labels": TRACKER_LABELS,
        "complete_trackers": complete_trackers,
        "incomplete_trackers": incomplete_trackers,
        "rows": paged_rows,
        "total_rows": total_rows,
        "total_all_rows": total_all_rows,
        "diff_count": diff_count,
        "missing_count": missing_count,
        "in_sync_count": in_sync_count,
        "page": current_page,
        "total_pages": total_pages,
        "view": resolved_view,
        "only_diff": resolved_view == "diff",
        "compare": compare_value,
        "compare_options": compare_options,
        "tracker_filter": valid_tracker_filter,
        "title_lang": resolved_lang,
        "title_languages": COMPARE_TITLE_LANGUAGES,
        "search_query": cleaned_query,
    }

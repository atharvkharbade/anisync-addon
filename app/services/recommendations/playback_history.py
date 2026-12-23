"""Normalize and cache only the anime rows needed for recommendations."""
import asyncio
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from math import ceil
from re import fullmatch

from app.api import nuvio, stremio
from app.lib.log import get_logger
from app.services import nuvio_user_auth
from app.services.db.playback_grants import HISTORY_CACHE, account_lock, db, expire, grants, selector
from app.services.stremio_credentials import stremio_key

logger = get_logger("recs")
CACHE_TTL = timedelta(hours=6)
MAX_ROWS = 20000
# Bump to rebuild cached playback history after a change to how rows are read or mapped.
PLAYBACK_HISTORY_VERSION = 3
ID_NAMES = ("mal_id", "anilist_id", "kitsu_id", "simkl_id")


@dataclass
class PlaybackHistory:
    rows: list[dict]
    complete: bool = True


def _mapped_ids(field: str, ids: set[str]) -> dict[str, dict]:
    candidates: dict[str, list[dict]] = {}
    ids = sorted(ids)
    for start in range(0, len(ids), 500):
        batch = ids[start:start + 500]
        values = batch + [int(value) for value in batch] if field.startswith("tmdb") else batch
        query = {field: {"$in": values}, "is_fallback": {"$ne": True}}
        projection = dict.fromkeys((field, *ID_NAMES), 1)
        for name in ("fribb_mappings", "id_cache"):
            for doc in db.get_collection(name).find(query, projection):
                fields = {
                    field: str(doc[field]) for field in ID_NAMES
                    if doc.get(field) and fullmatch(r"[1-9][0-9]{0,11}", str(doc[field]))
                }
                if fields.keys() & {"kitsu_id", "mal_id", "anilist_id"}:
                    candidates.setdefault(str(doc[field]), []).append(fields)
    resolved = {}
    for upstream_id, matches in candidates.items():
        combined = {}
        for match in sorted(matches, key=len, reverse=True):
            shared = combined.keys() & match.keys()
            if combined and (not shared or any(combined[key] != match[key] for key in shared)):
                break
            combined.update(match)
        else:
            resolved[upstream_id] = combined
    return resolved


def _season_entries(field: str, ids: set[str]) -> dict[str, list[tuple[int, dict]]]:
    """Map each upstream ID to its anime entries that name a TVDB season, oldest first within a season."""
    entries: dict[str, list[tuple[int, dict]]] = {}
    ids = sorted(ids)
    for start in range(0, len(ids), 500):
        batch = ids[start:start + 500]
        values = batch + [int(value) for value in batch] if field.startswith("tmdb") else batch
        projection = dict.fromkeys((field, "tvdb_season", *ID_NAMES), 1)
        for doc in db.get_collection("fribb_mappings").find(
            {field: {"$in": values}, "tvdb_season": {"$gt": 0}, "is_fallback": {"$ne": True}}, projection,
        ):
            fields = {
                name: str(doc[name]) for name in ID_NAMES
                if doc.get(name) and fullmatch(r"[1-9][0-9]{0,11}", str(doc[name]))
            }
            if type(doc.get("tvdb_season")) is int and fields.keys() & {"kitsu_id", "mal_id", "anilist_id"}:
                entries.setdefault(str(doc[field]), []).append((doc["tvdb_season"], fields))
    for found in entries.values():
        found.sort(key=lambda entry: (entry[0], int(entry[1].get("mal_id") or 10 ** 12)))
    return entries


def _episode_counts(entries: dict[str, list[tuple[int, dict]]]) -> dict[str, int]:
    # Cache only: a history read never waits on AniList for episode totals.
    anilist_ids = {
        int(fields["anilist_id"]) for found in entries.values() for _, fields in found if fields.get("anilist_id")
    }
    if not anilist_ids:
        return {}
    counts = {}
    for doc in db.get_collection("anime_features").find({"_id": {"$in": sorted(anilist_ids)}}, {"media.episodes": 1}):
        episodes = (doc.get("media") or {}).get("episodes")
        if type(episodes) is int and episodes > 0:
            counts[str(doc["_id"])] = episodes
    return counts


def _season_part(entries: list[tuple[int, dict]], season, episode, counts: dict[str, int]) -> list[dict]:
    """Pick the anime entry for one episode of a season that may be split into parts."""
    parts = [fields for entry_season, fields in entries if entry_season == season]
    if len(parts) <= 1:
        return parts
    if type(episode) is not int or episode < 1:
        return []
    first = 0
    for fields in parts:
        total = counts.get(fields.get("anilist_id") or "")
        if not total:
            return []
        if episode <= first + total:
            return [fields]
        first += total
    return []


def anime_rows(raw_rows: list[dict]) -> list[dict]:
    from .history import _show

    content_ids = {row["content_id"] for row in raw_rows}
    imdb_ids = {value for value in content_ids if fullmatch(r"tt[0-9]{1,15}", value)}
    mapped = _mapped_ids("imdb_id", imdb_ids)
    # TMDB movie and TV ids are separate namespaces, so each is looked up by the item's own type.
    tmdb = {}
    for movie, field in ((True, "tmdb_movie_id"), (False, "tmdb_tv_id")):
        numbers = {
            row["content_id"][5:] for row in raw_rows
            if bool(row.get("movie")) == movie and fullmatch(r"tmdb:[1-9][0-9]{0,11}", row["content_id"])
        }
        tmdb[movie] = _mapped_ids(field, numbers) if numbers else {}
    # One IMDb or TMDB series ID can cover several anime entries (one per season or part).
    shared = {
        "imdb": _season_entries("imdb_id", imdb_ids - mapped.keys()),
        "tmdb": _season_entries("tmdb_tv_id", {
            row["content_id"][5:] for row in raw_rows
            if not row.get("movie") and fullmatch(r"tmdb:[1-9][0-9]{0,11}", row["content_id"])
        } - tmdb[False].keys()),
    }
    counts = _episode_counts({**shared["imdb"], **shared["tmdb"]})
    rows = []
    for row in raw_rows:
        content_id = row["content_id"]
        status = row["status"]
        provider_id = fullmatch(r"(kitsu|mal|anilist):([1-9][0-9]{0,11})", content_id)
        if provider_id:
            matches = [{f"{provider_id[1]}_id": provider_id[2]}]
        elif content_id.startswith("tmdb:"):
            single = tmdb[bool(row.get("movie"))].get(content_id[5:])
            entries = [] if single or row.get("movie") else shared["tmdb"].get(content_id[5:], [])
            matches = [single] if single else []
        else:
            single = mapped.get(content_id)
            entries = [] if single else shared["imdb"].get(content_id, [])
            matches = [single] if single else []
        if row.get("whole_show") and not row.get("movie"):
            # Marking the whole show watched finishes every season it covers.
            status = "completed"
            if not matches and not provider_id:
                matches = [fields for _, fields in entries]
        elif not matches and not provider_id:
            matches = _season_part(entries, row.get("season"), row.get("episode"), counts)
        for ids in matches:
            rows.append(_show(
                row["title"], (), ids, status, None, updated_at=row.get("updated_at"), playback_only=True,
            ))
    return rows


def epoch_milliseconds(value) -> datetime | None:
    if not isinstance(value, (float, int)) or isinstance(value, bool) or value <= 0:
        return None
    try:
        return datetime.fromtimestamp(value / 1000, UTC)
    except (OverflowError, ValueError, OSError):
        return None


def _stremio_date(value) -> datetime | None:
    from .history import _date

    if isinstance(value, (int, float)) and value >= 100_000_000_000:
        return epoch_milliseconds(value)
    return _date(value)


def _positive(value) -> bool:
    return isinstance(value, (int, float)) and value > 0


def _content_id(value) -> str:
    return value if isinstance(value, str) else ""


def _video_position(video_id: str, content_id: str) -> tuple[int | None, int | None]:
    # Series video IDs look like "<content id>:<season>:<episode>".
    match = fullmatch(r"(.+):([0-9]{1,4}):([0-9]{1,5})", video_id)
    if not match or match[1] != content_id:
        return None, None
    return int(match[2]), int(match[3])


def _number(value) -> int | None:
    return value if type(value) is int and value >= 0 else None


def stremio_rows(items: list[dict]) -> PlaybackHistory:
    raw_rows = []
    complete = len(items) < MAX_ROWS
    for item in items[:MAX_ROWS]:
        content_id = _content_id(item.get("_id"))
        if content_id.startswith("mf") or item.get("type") not in ("anime", "series", "movie"):
            continue
        state = item.get("state")
        if state is None:
            state = {}
        if not isinstance(state, dict):
            complete = False
            continue
        watched = (
            stremio.has_watched_video(state.get("watched"))
            or _positive(state.get("timesWatched"))
            or _positive(state.get("flaggedWatched"))
        )
        duration = state.get("duration")
        offset = next((value for value in (state.get("timeOffset"), state.get("timeWatched")) if _positive(value)), 0)
        progress = bool(offset or _content_id(state.get("video_id")).strip())
        # Removed and temporary items can have playback, but cannot supply a library bookmark.
        if not (watched or progress) and (item.get("removed") or item.get("temp")):
            continue
        finished = item["type"] == "movie" and (
            watched or (_positive(duration) and _positive(offset) and offset >= duration * 0.9)
        )
        season, episode = _video_position(_content_id(state.get("video_id")), content_id)
        raw_rows.append({
            "content_id": content_id,
            "title": str(item.get("name") or "")[:300],
            "movie": item["type"] == "movie",
            "status": "completed" if finished else "watching" if watched or progress else "planning",
            "updated_at": _stremio_date(state.get("lastWatched")) or _stremio_date(item.get("_mtime")),
            "season": season,
            "episode": episode,
            # Stremio sets this when the whole title is marked watched.
            "whole_show": item["type"] != "movie" and _positive(state.get("flaggedWatched")),
        })
    return PlaybackHistory(anime_rows(raw_rows), complete)


async def _fetch_stremio(grant: dict) -> PlaybackHistory:
    try:
        return stremio_rows(await stremio.datastore_get_library(stremio_key(grant)))
    except stremio.InvalidKey:
        from app.services.stremio_renewal import renew_stremio_session
        new_key = await renew_stremio_session(grant)
        if new_key:
            return stremio_rows(await stremio.datastore_get_library(new_key))
        expire("stremio", grant)
        raise


def nuvio_rows(watched: list[dict], progress: list[dict]) -> list[dict]:
    # Series rows are single episodes, except a row with no season or episode, which marks the whole show.
    rows = []
    for records, is_watched, time_field in ((watched, True, "watched_at"), (progress, False, "last_watched")):
        for row in records:
            media_type = row.get("content_type")
            if media_type not in ("anime", "series", "movie"):
                continue
            position, duration = row.get("position"), row.get("duration")
            if not is_watched and not _positive(position):
                continue
            finished = media_type == "movie" and (
                is_watched or (_positive(duration) and position >= duration * 0.9)
            )
            season, episode = _number(row.get("season")), _number(row.get("episode"))
            rows.append({
                "content_id": _content_id(row.get("content_id")),
                "title": str(row.get("title") or "")[:300],
                "movie": media_type == "movie",
                "status": "completed" if finished else "watching",
                "updated_at": epoch_milliseconds(row.get(time_field)),
                "season": season,
                "episode": episode,
                # A watched series row without a season or episode is Nuvio's "mark whole show watched".
                "whole_show": is_watched and media_type != "movie" and row.get("season") is None and row.get("episode") is None,
            })
    return anime_rows(rows)


async def _fetch_nuvio(grant: dict) -> PlaybackHistory:
    async def pull(token: str) -> PlaybackHistory:
        profiles = await nuvio.profiles(token, grant["account_id"])
        profile = nuvio_user_auth.linked_profile(profiles, grant)
        progress = await nuvio.watch_progress(token, profile.index)
        watched = []
        complete = False
        for page in range(1, ceil(MAX_ROWS / nuvio.PAGE_SIZE) + 1):
            rows = await nuvio.watched_page(token, profile.index, page)
            watched.extend(rows[:nuvio.PAGE_SIZE])
            if len(rows) < nuvio.PAGE_SIZE:
                complete = len(progress) < nuvio.PROGRESS_LIMIT
                break
        return PlaybackHistory(nuvio_rows(watched, progress[:nuvio.PROGRESS_LIMIT]), complete)

    return await nuvio_user_auth.with_access(grant, pull)


async def fetch(provider: str, uid: str) -> PlaybackHistory:
    collection = db.get_collection(HISTORY_CACHE)
    try:
        # Missing is distinct from an expired grant or a failed read.
        grant = grants(provider).find_one({"_id": uid})
        if not grant:
            return PlaybackHistory([])
        if grant.get("expired"):
            return PlaybackHistory([], False)
        link_id = grant["link_id"]
        key = {"_id": f"{provider}:{uid}:{link_id}"}
        now = datetime.now(UTC)
        version = {"version": PLAYBACK_HISTORY_VERSION}
        cached = collection.find_one({**key, **version, "expires_at": {"$gt": now}})
        if cached:
            for row in cached["rows"]:
                for field in ("updated_at", "completed_at", "_status_at"):
                    if isinstance(row.get(field), datetime):
                        row[field] = row[field].replace(tzinfo=UTC)
            return PlaybackHistory(cached["rows"], cached["complete"])

        async with asyncio.timeout(45):
            snapshot = await (_fetch_stremio(grant) if provider == "stremio" else _fetch_nuvio(grant))
        # Serialize this DB-only publication with disconnect and account deletion.
        with account_lock(uid):
            if not grants(provider).find_one({**selector(grant), "expired": {"$ne": True}}, {"_id": 1}):
                return PlaybackHistory([], False)
            collection.update_one(key, {"$set": {
                "provider": provider, "uid": uid, "link_id": link_id,
                "rows": snapshot.rows, "complete": snapshot.complete, "expires_at": now + CACHE_TTL,
                **version,
            }}, upsert=True)
        return snapshot
    except Exception as error:
        logger.warning("%s recommendation history incomplete: %s", provider, type(error).__name__)
        return PlaybackHistory([], False)

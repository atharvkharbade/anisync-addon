"""Normalize and cache only the anime rows needed for recommendations."""
import asyncio
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from re import fullmatch

from app.api import nuvio, stremio
from app.lib.log import get_logger
from app.services import nuvio_user_auth
from app.services.db.playback_grants import HISTORY_CACHE, account_lock, db, expire, grants, selector

logger = get_logger("recs")
CACHE_TTL = timedelta(hours=6)
MAX_ROWS = 20000
STREMIO_HISTORY_VERSION = 2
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


def anime_rows(raw_rows: list[dict]) -> list[dict]:
    from .history import _show

    content_ids = {row["content_id"] for row in raw_rows}
    mapped = _mapped_ids("imdb_id", {value for value in content_ids if fullmatch(r"tt[0-9]{1,15}", value)})
    # TMDB movie and TV ids are separate namespaces, so each is looked up by the item's own type.
    tmdb = {}
    for movie, field in ((True, "tmdb_movie_id"), (False, "tmdb_tv_id")):
        numbers = {
            row["content_id"][5:] for row in raw_rows
            if bool(row.get("movie")) == movie and fullmatch(r"tmdb:[1-9][0-9]{0,11}", row["content_id"])
        }
        tmdb[movie] = _mapped_ids(field, numbers) if numbers else {}
    rows = []
    for row in raw_rows:
        content_id = row["content_id"]
        provider_id = fullmatch(r"(kitsu|mal|anilist):([1-9][0-9]{0,11})", content_id)
        if provider_id:
            ids = {f"{provider_id[1]}_id": provider_id[2]}
        elif content_id.startswith("tmdb:"):
            ids = tmdb[bool(row.get("movie"))].get(content_id[5:])
        else:
            ids = mapped.get(content_id)
        if ids:
            rows.append(_show(
                row["title"], (), ids, row["status"], None, updated_at=row.get("updated_at"), playback_only=True,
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
        raw_rows.append({
            "content_id": content_id,
            "title": str(item.get("name") or "")[:300],
            "movie": item["type"] == "movie",
            "status": "completed" if finished else "watching" if watched or progress else "planning",
            "updated_at": _stremio_date(state.get("lastWatched")) or _stremio_date(item.get("_mtime")),
        })
    return PlaybackHistory(anime_rows(raw_rows), complete)


async def _fetch_stremio(grant: dict) -> PlaybackHistory:
    try:
        return stremio_rows(await stremio.datastore_get_library(grant["auth_key"]))
    except stremio.InvalidKey:
        from app.services.stremio_renewal import renew_stremio_session
        new_key = await renew_stremio_session(grant)
        if new_key:
            return stremio_rows(await stremio.datastore_get_library(new_key))
        expire("stremio", grant)
        raise


def nuvio_rows(watched: list[dict], progress: list[dict]) -> list[dict]:
    # Unverified: watch history entries represent episodes for series; presence only establishes Watching.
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
            rows.append({
                "content_id": _content_id(row.get("content_id")),
                "title": str(row.get("title") or "")[:300],
                "movie": media_type == "movie",
                "status": "completed" if finished else "watching",
                "updated_at": epoch_milliseconds(row.get(time_field)),
            })
    return anime_rows(rows)


async def _fetch_nuvio(grant: dict) -> PlaybackHistory:
    async def pull(token: str) -> PlaybackHistory:
        profiles = await nuvio.profiles(token, grant["account_id"])
        profile = nuvio_user_auth.linked_profile(profiles, grant)
        progress = await nuvio.watch_progress(token, profile.index)
        watched = []
        complete = False
        for page in range(1, MAX_ROWS // nuvio.PAGE_SIZE + 1):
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
        version = {"version": STREMIO_HISTORY_VERSION} if provider == "stremio" else {}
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

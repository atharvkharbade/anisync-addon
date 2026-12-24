"""Sync unfinished episode resume positions between Stremio and Nuvio."""

from datetime import UTC, datetime, timedelta

import httpx

from app.api import nuvio, stremio
from app.lib.anilist_covers import stable_image
from app.lib.log import get_logger
from app.services import nuvio_user_auth, stremio_watched_push
from app.services.db import db
from app.services.db import events as store
from app.services.db.playback_grants import grants
from app.services.db.write_leases import claim_write_lease, release_write_lease
from app.services.progress_sync import DEFAULT_TRACKING_THRESHOLD, ParsedId, ResolvedIds, resolve_ids, tracking_threshold
from app.services.stremio_credentials import stremio_key
from app.services.stremio_renewal import RenewalUnavailable, renew_stremio_session
from app.services.watched_titles import WatchedTitle
from config import kitsu_login_enabled

_logger = get_logger("sync")
MIN_RESUME_MS = 60_000
WAIT_AFTER_EVENT = timedelta(minutes=5)
LEASE_BUSY_DELAY = timedelta(seconds=30)
MAX_PLAYING = timedelta(hours=3)
LEASE_SECONDS = 60
WRITE_TTL = timedelta(days=14)
SAME_POS_WINDOW_MS = 30_000
SAME_TIME_WINDOW_S = 120
CLEAR_POS_TOLERANCE_MS = 2_000
_PROVIDERS = ("stremio", "nuvio")


class _NonRetryableSkip(Exception):
    def __init__(self, reason: str):
        super().__init__(reason)
        self.reason = reason


def _log(provider: str, uid: str, video: str, action: str, reason: str) -> None:
    _logger.info(
        "Resume sync provider=%s uid_ref=%s video=%s action=%s reason=%s",
        provider,
        str(uid)[:4],
        video,
        action,
        reason,
    )


def _utc(dt: datetime | None) -> datetime | None:
    if not isinstance(dt, datetime):
        return None
    return dt.replace(tzinfo=UTC) if dt.tzinfo is None else dt.astimezone(UTC)


def _naive(dt: datetime) -> datetime:
    return dt.astimezone(UTC).replace(tzinfo=None) if dt.tzinfo else dt


def _parse_iso(value) -> datetime | None:
    if not isinstance(value, str) or not value:
        return None
    try:
        return _utc(datetime.fromisoformat(value.replace("Z", "+00:00")))
    except ValueError:
        return None


def _iso_ms(dt: datetime) -> str:
    return _utc(dt).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def _epoch_ms(dt: datetime) -> int:
    return int(_utc(dt).timestamp() * 1000)


def _reaches(pos: int, dur: int, thresh: int) -> bool:
    return dur > 0 and pos * 100 >= dur * thresh


def _record_write(uid: str, provider: str, record_key: str, content_id: str, video_id: str, position_ms: int, now: datetime) -> None:
    doc_id = f"{uid}:{provider}:{record_key}"
    store.resume_writes.replace_one(
        {"_id": doc_id},
        {
            "_id": doc_id,
            "uid": uid,
            "provider": provider,
            "content_id": content_id,
            "video_id": video_id,
            "position_ms": int(position_ms),
            "written_at": now,
            "purge_at": now + WRITE_TTL,
        },
        upsert=True,
    )


def _nuvio_has_newer(
    rows: list[dict],
    content_ids: set[str],
    video_ids: set[str],
    progress_key: str,
    season: int,
    episode: int,
    pos: int,
    event_ms: int,
) -> bool:
    for row in rows:
        if not isinstance(row, dict):
            continue
        same_ep = (
            row.get("progress_key") == progress_key
            or row.get("video_id") in video_ids
            or (
                row.get("content_id") in content_ids
                and row.get("episode") == episode
                and (row.get("season") or 1) == season
            )
        )
        if not same_ep:
            continue
        row_lw = row.get("last_watched")
        if isinstance(row_lw, (int, float)):
            if row_lw >= event_ms or abs(event_ms - row_lw) <= SAME_TIME_WINDOW_S * 1000:
                return True
        row_pos = row.get("position")
        if isinstance(row_pos, (int, float)):
            if row_pos >= pos or abs(pos - row_pos) <= SAME_POS_WINDOW_MS:
                return True
    return False


def _stremio_has_newer(
    state: dict,
    same_episode_videos: set[str],
    pos: int,
    event_dt: datetime,
) -> bool:
    lw_dt = _parse_iso(state.get("lastWatched"))
    vid = state.get("video_id")
    time_off = state.get("timeOffset")
    if vid in same_episode_videos:
        if lw_dt and (lw_dt >= event_dt or abs((event_dt - lw_dt).total_seconds()) <= SAME_TIME_WINDOW_S):
            return True
        if isinstance(time_off, (int, float)) and (time_off >= pos or abs(pos - time_off) <= SAME_POS_WINDOW_MS):
            return True
    elif isinstance(vid, str) and vid:
        if lw_dt and lw_dt >= event_dt:
            return True
    return False


async def _load_kitsu_show_meta(kitsu_id: str, user: dict) -> tuple[str, str | None]:
    doc = db.get_collection("kitsu_meta_cache").find_one(
        {"kitsu_id": kitsu_id}, {"data.data.attributes": 1}
    )
    attrs = ((doc or {}).get("data") or {}).get("data", {}).get("attributes") or {}
    if not attrs:
        from app.routes.meta.fetchers import fetch_kitsu_meta

        allow_nsfw = not user.get("hide_nsfw", True) and kitsu_login_enabled()
        try:
            fetched = await fetch_kitsu_meta(kitsu_id, allow_nsfw=allow_nsfw)
        except Exception:
            fetched = {}
        attrs = ((fetched or {}).get("data") or {}).get("attributes") or {}
    titles = attrs.get("titles") or {}
    title = attrs.get("canonicalTitle") or titles.get("en") or titles.get("en_jp") or "Unknown Title"
    poster = stable_image(attrs.get("posterImage") or {}, "original", "large", "medium") or None
    return str(title)[:300], poster


RETRYABLE_ERRORS = (httpx.HTTPError, TimeoutError, nuvio.NuvioError, stremio.StremioError, RenewalUnavailable)


async def _stremio_with_key(grant: dict, operation):
    try:
        return await operation(stremio_key(grant))
    except stremio.InvalidKey as err:
        new_key = await renew_stremio_session(grant)
        if not new_key:
            raise _NonRetryableSkip("error:InvalidKey") from err
        try:
            return await operation(new_key)
        except stremio.InvalidKey as retry_err:
            raise _NonRetryableSkip("error:InvalidKey") from retry_err


def _pick_stremio_copy(kitsu_id: str, items: list[dict], preferred_aliases: tuple[str, ...]) -> tuple[str | None, dict | None]:
    by_id = {item["_id"]: item for item in items if isinstance(item, dict) and item.get("_id")}
    if not by_id:
        return None, None
    if len(by_id) < sum(1 for item in items if isinstance(item, dict) and item.get("_id")):
        # The same entry is listed twice, and which copy a save would change is unknown.
        raise _NonRetryableSkip("stremio_listed_twice")
    if len(by_id) == 1:
        key = next(iter(by_id))
        return key, by_id[key]
    dummy = WatchedTitle(kitsu_id, "series", 1, 1, "", aliases=preferred_aliases)
    target = stremio_watched_push._preferred_copy(dummy, by_id)
    if target is None:
        raise _NonRetryableSkip("stremio_foreign")
    return target, by_id[target]


async def _push_nuvio(uid: str, grant: dict, ids: ResolvedIds, aliases: tuple[str, ...], season: int, episode: int, pos: int, dur: int, event_dt: datetime, now: datetime) -> str:
    content_id = f"kitsu:{ids.kitsu_id}"
    video_id = f"{content_id}:{episode}"
    progress_key = f"{content_id}_s{season}e{episode}"
    content_ids = {content_id, *aliases}
    video_ids = {f"{cid}:{episode}" for cid in content_ids}
    event_ms = _epoch_ms(event_dt)

    async def run(token: str) -> str:
        profiles = await nuvio.profiles(token, grant["account_id"])
        profile = nuvio_user_auth.linked_profile(profiles, grant)
        rows = await nuvio.watch_progress(token, profile.index)
        if _nuvio_has_newer(rows, content_ids, video_ids, progress_key, season, episode, pos, event_ms):
            return "newer_in_app"
        entry = {
            "content_id": content_id,
            "content_type": "series",
            "video_id": video_id,
            "season": season,
            "episode": episode,
            "position": int(pos),
            "duration": int(dur),
            "last_watched": event_ms,
            "progress_key": progress_key,
        }
        await nuvio.push_watch_progress(token, profile.index, [entry])
        _record_write(uid, "nuvio", progress_key, content_id, video_id, int(pos), now)
        return "write"

    return await nuvio_user_auth.with_access(grant, run)


async def _push_stremio(uid: str, grant: dict, user: dict, ids: ResolvedIds, aliases: tuple[str, ...], episode: int, pos: int, dur: int, event_dt: datetime, now: datetime) -> str:
    content_id = f"kitsu:{ids.kitsu_id}"
    target_video = f"{content_id}:{episode}"
    lookup_ids = [content_id, *aliases]
    same_episode_videos = {f"{cid}:{episode}" for cid in lookup_ids}
    event_utc = _utc(event_dt)
    now_utc = _utc(now)

    def build_updated(target_id: str | None, item: dict | None, title: str, poster: str | None) -> tuple[dict, str | None]:
        if item is not None:
            state = item.get("state") or {}
            if _stremio_has_newer(state, same_episode_videos, pos, event_utc):
                raise _NonRetryableSkip("newer_in_app")
            updated = {
                **item,
                "removed": False,
                "temp": False,
                "_mtime": _iso_ms(now_utc),
                "state": {
                    **state,
                    "video_id": target_video,
                    "timeOffset": int(pos),
                    "duration": int(dur),
                    "lastWatched": _iso_ms(event_utc),
                },
            }
            return updated, item.get("_mtime")
        wt = WatchedTitle(ids.kitsu_id, "series", episode, episode, title, poster=poster, updated_at=event_utc)
        fresh = stremio_watched_push._new_item(wt, now_utc)
        fresh["removed"] = False
        fresh["temp"] = False
        fresh["state"]["video_id"] = target_video
        fresh["state"]["timeOffset"] = int(pos)
        fresh["state"]["duration"] = int(dur)
        fresh["state"]["lastWatched"] = _iso_ms(event_utc)
        return fresh, None

    items = await _stremio_with_key(grant, lambda k: stremio.datastore_get_library(k, ids=lookup_ids))
    target_id, existing = _pick_stremio_copy(ids.kitsu_id, items, aliases)
    title, poster = ("", None) if existing is not None else await _load_kitsu_show_meta(ids.kitsu_id, user)
    candidate, expected_mtime = build_updated(target_id, existing, title, poster)

    # Re-read right before writing to detect concurrent changes and retry once.
    for attempt in range(2):
        latest_items = await _stremio_with_key(grant, lambda k: stremio.datastore_get_library(k, ids=lookup_ids))
        latest_id, latest_item = _pick_stremio_copy(ids.kitsu_id, latest_items, aliases)
        latest_mtime = latest_item.get("_mtime") if latest_item is not None else None
        if latest_id == target_id and latest_mtime == expected_mtime:
            await _stremio_with_key(grant, lambda k: stremio.datastore_put_library(k, [candidate]))
            _record_write(uid, "stremio", content_id, content_id, target_video, int(pos), now)
            return "write"
        if attempt == 0:
            target_id, existing = latest_id, latest_item
            if existing is None and not title:
                title, poster = await _load_kitsu_show_meta(ids.kitsu_id, user)
            candidate, expected_mtime = build_updated(target_id, existing, title, poster)
    raise _NonRetryableSkip("error:MtimeConflict")


def _active_grant(uid: str, consent: str | None, provider: str) -> tuple[dict | None, str | None]:
    if not store.active_user(uid, consent):
        return None, "switched_off"
    grant = grants(provider).find_one({"_id": uid})
    if not grant:
        return None, "switched_off"
    if grant.get("expired") or grant.get("resume_sync_enabled") is not True:
        return None, "switched_off"
    return grant, None


async def push_resume(job: dict) -> bool | None:
    """Process a delayed resume-point write job. Returns None if requeued, False if settled, True to retry."""
    uid = job["uid"]
    video = job["video"]
    consent = job.get("consent")
    now = store.utc_now()

    user = store.active_user(uid, consent)
    if not user:
        _log("all", uid, video, "skip", "switched_off")
        return False

    enabled_providers = [
        p for p in _PROVIDERS
        if (g := grants(p).find_one({"_id": uid})) and not g.get("expired") and g.get("resume_sync_enabled") is True
    ]
    if not enabled_providers:
        for p in _PROVIDERS:
            if grants(p).find_one({"_id": uid}, {"_id": 1}):
                _log(p, uid, video, "skip", "switched_off")
        return False

    sess = store.sessions.find_one({"_id": f"{uid}:{video}"})
    if not sess or sess.get("consent") != consent:
        return False
    event_at = sess.get("updated_at")
    if not isinstance(event_at, datetime):
        return False
    if sess.get("state") == "playing":
        # Still playing: its position is only the start sample, so wait for the next pause or stop.
        if _naive(event_at) > now - MAX_PLAYING:
            store.requeue_job(job, max(_naive(event_at), now) + WAIT_AFTER_EVENT)
            for p in enabled_providers:
                _log(p, uid, video, "skip", "still_playing")
            return None
        return False

    pos = sess.get("current_time") or 0
    dur = sess.get("duration") or 0
    thresh = sess.get("threshold") or tracking_threshold(user.get("tracking_events_threshold")) or DEFAULT_TRACKING_THRESHOLD
    if pos < MIN_RESUME_MS or dur <= 0 or _reaches(pos, dur, thresh):
        return False

    parsed = ParsedId(**job["parsed"])
    if parsed.season == 0:
        return False
    ids = ResolvedIds(**job["ids"]) if "ids" in job else await resolve_ids(parsed)
    if not ids.kitsu_id:
        for p in enabled_providers:
            _log(p, uid, video, "skip", "no_kitsu_id")
        return False

    aliases = tuple(
        f"{prefix}:{val}"
        for prefix, val in (("mal", ids.mal_id), ("anilist", ids.anilist_id), ("simkl", ids.simkl_id))
        if val
    )
    season = parsed.season if parsed.season is not None else 1
    episode = parsed.episode
    prev_event_at = job.get("last_event_at")
    if isinstance(prev_event_at, datetime) and _naive(event_at) > _naive(prev_event_at):
        outcomes = {}
        store.jobs.update_one(store.owned_job(job), {"$set": {"outcomes": {}, "last_event_at": _naive(event_at)}})
    else:
        outcomes = dict(job.get("outcomes") or {})
        if prev_event_at is None:
            store.jobs.update_one(store.owned_job(job), {"$set": {"last_event_at": _naive(event_at)}})
    needs_retry = False

    for provider in _PROVIDERS:
        if outcomes.get(provider) == "ok":
            continue
        live_grant, skip_reason = _active_grant(uid, consent, provider)
        if not live_grant:
            if grants(provider).find_one({"_id": uid}, {"_id": 1}):
                _log(provider, uid, video, "skip", skip_reason or "switched_off")
            outcomes[provider] = "ok"
            continue

        lease_key = f"watched-push:{provider}:{uid}"
        owner = claim_write_lease(lease_key, duration=LEASE_SECONDS)
        if not owner:
            store.requeue_job(job, now + LEASE_BUSY_DELAY)
            _log(provider, uid, video, "skip", "lease_busy")
            return None

        try:
            if provider == "nuvio":
                res_reason = await _push_nuvio(uid, live_grant, ids, aliases, season, episode, pos, dur, event_at, now)
            else:
                res_reason = await _push_stremio(uid, live_grant, user, ids, aliases, episode, pos, dur, event_at, now)
            if res_reason == "write":
                _log(provider, uid, video, "write", "-")
            else:
                _log(provider, uid, video, "skip", res_reason)
            outcomes[provider] = "ok"
        except _NonRetryableSkip as skip:
            _log(provider, uid, video, "skip", skip.reason)
            outcomes[provider] = "ok"
        except Exception as err:
            reason = stremio.error_reason(err)
            _log(provider, uid, video, "skip", reason)
            if isinstance(err, RETRYABLE_ERRORS):
                needs_retry = True
                outcomes[provider] = "retry"
            else:
                outcomes[provider] = "ok"
        finally:
            try:
                release_write_lease(lease_key, owner)
            except Exception:
                pass
        store.jobs.update_one(store.owned_job(job), {"$set": {f"outcomes.{provider}": outcomes[provider]}})

    if needs_retry:
        return True

    fresh = store.sessions.find_one({"_id": f"{uid}:{video}"})
    fresh_at = fresh.get("updated_at") if fresh else None
    if (
        fresh and fresh.get("consent") == consent and isinstance(fresh_at, datetime)
        and _naive(fresh_at) > _naive(event_at) and not job.get("post_write_requeued")
    ):
        store.jobs.update_one(store.owned_job(job), {"$set": {"post_write_requeued": True, "outcomes": {}}})
        store.requeue_job(job, store.utc_now() + WAIT_AFTER_EVENT)
        return None
    return False


async def _clear_nuvio(uid: str, grant: dict, content_id: str, records: list[dict], video: str) -> None:
    async def run(token: str) -> None:
        profiles = await nuvio.profiles(token, grant["account_id"])
        profile = nuvio_user_auth.linked_profile(profiles, grant)
        rows = await nuvio.watch_progress(token, profile.index)
        by_key = {row.get("progress_key"): row for row in rows if isinstance(row, dict) and row.get("progress_key")}
        keys_to_delete = []
        for rec in records:
            pkey = rec["_id"].split(":nuvio:", 1)[1]
            row = by_key.get(pkey)
            if (
                row
                and row.get("video_id") == rec.get("video_id")
                and isinstance(row.get("position"), (int, float))
                and abs(row["position"] - rec["position_ms"]) <= CLEAR_POS_TOLERANCE_MS
            ):
                keys_to_delete.append(pkey)
            else:
                _log("nuvio", uid, rec.get("video_id") or video, "skip", "user_changed")
                store.resume_writes.delete_one({"_id": rec["_id"]})
        if keys_to_delete:
            await nuvio.delete_watch_progress(token, profile.index, keys_to_delete)
            for rec in records:
                pkey = rec["_id"].split(":nuvio:", 1)[1]
                if pkey in keys_to_delete:
                    store.resume_writes.delete_one({"_id": rec["_id"]})
                    _log("nuvio", uid, rec.get("video_id") or video, "clear", "-")

    await nuvio_user_auth.with_access(grant, run)


async def _clear_stremio(uid: str, grant: dict, ids: ResolvedIds, aliases: tuple[str, ...], rec: dict, video: str, whole_show: bool) -> None:
    content_id = f"kitsu:{ids.kitsu_id}"
    lookup_ids = [content_id, *aliases]
    items = await _stremio_with_key(grant, lambda k: stremio.datastore_get_library(k, ids=lookup_ids))
    _, item = _pick_stremio_copy(ids.kitsu_id, items, aliases)
    if item is None:
        _log("stremio", uid, video, "skip", "user_changed")
        store.resume_writes.delete_one({"_id": rec["_id"]})
        return
    state = item.get("state") or {}
    time_off = state.get("timeOffset")
    matches_write = (
        state.get("video_id") == rec.get("video_id")
        and isinstance(time_off, (int, float))
        and abs(time_off - rec["position_ms"]) <= CLEAR_POS_TOLERANCE_MS
    )
    if not matches_write:
        _log("stremio", uid, video, "skip", "user_changed")
        store.resume_writes.delete_one({"_id": rec["_id"]})
        return
    now_utc = _utc(store.utc_now())
    cleared = {
        **item,
        "_mtime": _iso_ms(now_utc),
        "state": {
            **state,
            "video_id": None,
            "timeOffset": 0,
        },
    }
    await _stremio_with_key(grant, lambda k: stremio.datastore_put_library(k, [cleared]))
    store.resume_writes.delete_one({"_id": rec["_id"]})
    _log("stremio", uid, rec.get("video_id") or video, "clear", "-")


async def clear_resume(job: dict) -> bool | None:
    """Clear previously synced resume points when an episode or show finishes."""
    uid = job["uid"]
    video = job["video"]
    consent = job.get("consent")
    whole_show = bool(job.get("whole_show"))
    now = store.utc_now()

    user = store.active_user(uid, consent)
    if not user:
        return False

    parsed = ParsedId(**job["parsed"])
    ids = ResolvedIds(**job["ids"]) if "ids" in job else await resolve_ids(parsed)
    if not ids.kitsu_id:
        return False

    content_id = f"kitsu:{ids.kitsu_id}"
    aliases = tuple(
        f"{prefix}:{val}"
        for prefix, val in (("mal", ids.mal_id), ("anilist", ids.anilist_id), ("simkl", ids.simkl_id))
        if val
    )
    season = parsed.season if parsed.season is not None else 1
    episode = parsed.episode
    target_video = f"{content_id}:{episode}"
    progress_key = f"{content_id}_s{season}e{episode}"
    outcomes = dict(job.get("outcomes") or {})
    needs_retry = False

    for provider in _PROVIDERS:
        if outcomes.get(provider) == "ok":
            continue
        if provider == "nuvio":
            if whole_show:
                records = list(store.resume_writes.find({"uid": uid, "provider": "nuvio", "content_id": content_id}))
            else:
                rec = store.resume_writes.find_one({"_id": f"{uid}:nuvio:{progress_key}"})
                records = [rec] if rec else []
        else:
            rec = store.resume_writes.find_one({"_id": f"{uid}:stremio:{content_id}"})
            if rec and (whole_show or rec.get("video_id") == target_video):
                records = [rec]
            else:
                records = []

        if not records:
            outcomes[provider] = "ok"
            continue

        live_grant, skip_reason = _active_grant(uid, consent, provider)
        if not live_grant:
            if grants(provider).find_one({"_id": uid}, {"_id": 1}):
                _log(provider, uid, video, "skip", skip_reason or "switched_off")
            outcomes[provider] = "ok"
            continue

        lease_key = f"watched-push:{provider}:{uid}"
        owner = claim_write_lease(lease_key, duration=LEASE_SECONDS)
        if not owner:
            store.requeue_job(job, now + LEASE_BUSY_DELAY)
            _log(provider, uid, video, "skip", "lease_busy")
            return None

        try:
            if provider == "nuvio":
                await _clear_nuvio(uid, live_grant, content_id, records, video)
            else:
                await _clear_stremio(uid, live_grant, ids, aliases, records[0], video, whole_show)
            outcomes[provider] = "ok"
        except _NonRetryableSkip as skip:
            _log(provider, uid, video, "skip", skip.reason)
            outcomes[provider] = "ok"
        except Exception as err:
            reason = stremio.error_reason(err)
            _log(provider, uid, video, "skip", reason)
            if isinstance(err, RETRYABLE_ERRORS):
                needs_retry = True
                outcomes[provider] = "retry"
            else:
                outcomes[provider] = "ok"
        finally:
            try:
                release_write_lease(lease_key, owner)
            except Exception:
                pass
        store.jobs.update_one(store.owned_job(job), {"$set": {f"outcomes.{provider}": outcomes[provider]}})

    return True if needs_retry else False



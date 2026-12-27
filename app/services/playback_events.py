import asyncio
from dataclasses import asdict
from datetime import UTC, datetime, timedelta
from functools import partial
from secrets import token_hex

from quart import current_app

from app.lib.log import get_logger
from app.services.db import events as store
from app.services.db import get_user_anime_meta_status
from app.services.db.write_leases import claim_write_lease, release_write_lease
from app.services.progress_sync import (
    DEFAULT_TRACKING_THRESHOLD,
    TRACKER_TOKENS,
    ParsedId,
    ResolvedIds,
    progress_sync_enabled,
    record_sync_results,
    resolve_ids,
    sync_episode,
    tracking_threshold,
)
from app.services.simkl_scrobble import sync_scrobble
from app.services.sync_result import TrackerResult

_logger = get_logger("sync")
_COUNT_TRACKERS = {"mal", "anilist", "kitsu"}
_JOB_TRACKERS = {"stop": _COUNT_TRACKERS, "simkl_stop": {"simkl"}}
_JOB_SOURCES = {"library_watched": "library", "fallback": "subtitles", "recovery": "recovery"}
_RETRY_SKIPS = {"busy", "rate limited", "watchlist check in progress", "temporary auth cooldown", "no usable token"}
_OK_SKIPS = {"no update needed", "already up to date", "playback saved", "previous watch confirmed"}
_NO_IDS = ResolvedIds(None, None, None, None)
_running = 0


class EventWriteCancelled(Exception):
    pass


def video_key(parsed: ParsedId) -> str:
    prefix = f"{parsed.source}:{parsed.id}"
    return f"{prefix}:{parsed.episode}" if parsed.season is None else f"{prefix}:{parsed.season}:{parsed.episode}"


def reaches(position, duration, threshold) -> bool:
    return duration > 0 and position * 100 >= duration * threshold


def accept_player(user, content_type, parsed, action, position, duration):
    uid, consent, video, now = str(user["uid"]), user.get("tracking_events_revision"), video_key(parsed), store.utc_now()
    played, changed = store.update_player(
        uid, video, consent, action, position, duration, asdict(parsed), content_type,
        tracking_threshold(user.get("tracking_events_threshold")), now,
    )
    if played is None:
        # Another event for this episode replaced this one, and does the rest itself.
        store.cancel_fallback(uid, video, consent)
        return [], None
    job_ids = []
    if action == "stop":
        data = {field: played[field] for field in ("parsed", "content_type", "current_time", "duration", "threshold")}
        if played["content_type"] != "movie":
            job_ids.append(store.enqueue(uid, video, played["generation"], "simkl_stop", consent, now=now, **data))
        if reaches(played["current_time"], played["duration"], played["threshold"]):
            job_ids.append(store.enqueue(uid, video, played["generation"], "stop", consent, now=now, **data))
    store.cancel_fallback(uid, video, consent)
    if content_type != "movie" and parsed.season != 0:
        due_at = now + timedelta(minutes=5)
        if action == "start":
            store.bump_resume(uid, video, consent, due_at)
        elif action in ("pause", "stop"):
            pos, dur, thresh = played["current_time"], played["duration"], played["threshold"]
            if reaches(pos, dur, thresh):
                if action == "stop":
                    store.cancel_resume(uid, video, consent)
                    if store.has_resume_target(uid):
                        store.enqueue(
                            uid, video, played["generation"], "resume_clear", consent, now=now,
                            parsed=played["parsed"], content_type=content_type, whole_show=False,
                        )
            elif dur > 0 and pos >= 60_000 and store.has_resume_target(uid):
                store.enqueue_resume(
                    uid, video, consent, due_at=due_at, event_at=now,
                    parsed=played["parsed"], content_type=content_type, now=now,
                )
    mirror = (
        content_type != "movie" and action != "stop" and changed
        and played.get("mirrored_at") == now and progress_sync_enabled(user, "simkl")
    )
    return job_ids, played if mirror else None


def accept_library(user, content_type, parsed, videos) -> str:
    uid = str(user["uid"])
    consent = user.get("tracking_events_revision")
    now = store.utc_now()
    if content_type != "movie":
        has_target = store.has_resume_target(uid)
        if videos:
            for ep in videos:
                if ep.season == 0:
                    continue
                ep_video = video_key(ep)
                store.cancel_resume(uid, ep_video, consent)
                if has_target:
                    store.enqueue(
                        uid, ep_video, token_hex(12), "resume_clear", consent, now=now,
                        parsed=asdict(ep), content_type=content_type, whole_show=False,
                    )
        else:
            store.cancel_show_resumes(uid, f"{parsed.source}:{parsed.id}", consent)
            if has_target:
                store.enqueue(
                    uid, f"{parsed.source}:{parsed.id}", token_hex(12), "resume_clear", consent, now=now,
                    parsed=asdict(parsed), content_type=content_type, whole_show=True,
                )
    return store.enqueue(
        uid, f"{parsed.source}:{parsed.id}", token_hex(12), "library_watched",
        consent, now=now, parsed=asdict(parsed), content_type=content_type,
        videos=[asdict(episode) for episode in videos],
    )


def schedule_event_work(job_ids, mirror=None, action=None):
    global _running
    if not (job_ids or mirror) or _running >= 500:
        return
    _running += 1
    try:
        current_app.add_background_task(_run_immediate, job_ids, mirror, action)
    except Exception:
        _running -= 1
        raise


async def _run_immediate(job_ids, mirror, action):
    global _running
    try:
        for job_id in job_ids:
            job = store.claim_job(job_id)
            if job:
                await process_job(job)
        if mirror:
            await _mirror(mirror, action)
    except Exception as error:
        _logger.warning("Playback event background task failed: %s", type(error).__name__)
    finally:
        _running -= 1


def _session_is_current(played) -> bool:
    return store.sessions.find_one(
        {
            "_id": f"{played['uid']}:{played['video']}", "generation": played["generation"],
            "mirror_state": played["mirror_state"], "state": played["state"], "mirrored_at": played["mirrored_at"],
        },
        {"_id": 1},
    ) is not None


def _authorized(uid, consent, original, tracker, token):
    current = store.active_user(uid, consent)
    if not current or not progress_sync_enabled(current, tracker):
        raise EventWriteCancelled
    if current.get("sync_unlisted", True) != original.get("sync_unlisted", True):
        raise EventWriteCancelled
    if tracker == "kitsu":
        linked = current.get("kitsu_link_id") == original.get("kitsu_link_id")
    else:
        account = f"{tracker}_id"
        linked = current.get(account) == original.get(account) and not current.get(f"{tracker}_token_expired")
        linked = linked and current.get(TRACKER_TOKENS[tracker]) == token
    if not linked:
        raise EventWriteCancelled


async def _mirror(played, action):
    deadline = asyncio.timeout(25)

    def before_write(token):
        if not _session_is_current(played):
            raise EventWriteCancelled
        _authorized(played["uid"], played["consent"], user, "simkl", token)
        if asyncio.get_running_loop().time() >= deadline.when():
            raise TimeoutError

    user = store.active_user(played["uid"], played["consent"])
    if user and _session_is_current(played):
        async with deadline:
            ids = await resolve_ids(ParsedId(**played["parsed"]))
            await sync_scrobble(user, ids, played, action, before_write)


def _job_is_current(job):
    if not store.jobs.find_one(store.owned_job(job), {"_id": 1}):
        return False
    if job["kind"] == "fallback":
        return not store.player_updated(
            job["uid"], job["video"], job["consent"], job["created_at"] - timedelta(seconds=60)
        )
    if job["kind"] == "recovery":
        return store.sessions.find_one(
            {"_id": f"{job['uid']}:{job['video']}", "revision": job["session_revision"]}, {"_id": 1}
        ) is not None
    return True


def _classify(result):
    if result.status == "ok" or result.reason in _OK_SKIPS:
        return "ok"
    if result.status == "fail" or result.reason in _RETRY_SKIPS:
        return "retry"
    return "final"


def _title_id(ids, parsed) -> str:
    return ids.kitsu_id or f"{parsed.source}:{parsed.id}"


def _watch_key(uid, title, episode, season=None) -> str:
    # Season 1 (or none) keeps the plain key so stops and library marks of the same episode match.
    if season is None or season == 1:
        return f"{uid}:{title}:{episode}"
    return f"{uid}:{title}:s{season}:{episode}"


def _aired_episode_cap(ids) -> int | None:
    """Newest aired episode of a show that is still airing; None when it has finished or nothing is known."""
    from app.services.db import db

    try:
        if ids.anilist_id and str(ids.anilist_id).isdigit():
            doc = db.get_collection("anilist_airing_cache").find_one(
                {"anilist_id": int(ids.anilist_id)}, {"status": 1, "nextAiringEpisode": 1},
            )
            if doc:
                nxt = doc.get("nextAiringEpisode") or {}
                upcoming = nxt.get("episode")
                if type(upcoming) is int and upcoming > 0:
                    airing_at = nxt.get("airingAt")
                    now_epoch = int(datetime.now(UTC).timestamp())
                    if type(airing_at) is int and airing_at <= now_epoch:
                        return upcoming
                    return upcoming - 1
                if doc.get("status") == "NOT_YET_RELEASED":
                    return 0
        if ids.mal_id and str(ids.mal_id).isdigit():
            now = datetime.now(UTC).replace(tzinfo=None)
            aired = 0
            min_upcoming = None
            for row in db.get_collection("animeschedule_episodes").find(
                {"mal_id": {"$in": [str(ids.mal_id), int(ids.mal_id)]}, "evidence_only": {"$ne": True}},
                {"episode": 1, "at": 1, "kind": 1, "until": 1},
            ):
                at, number = row.get("at"), row.get("episode")
                if not isinstance(at, datetime) or type(number) is not int:
                    continue
                if row.get("kind") == "delayed":
                    until = row.get("until")
                    if isinstance(until, datetime) and until.replace(tzinfo=None) <= now:
                        continue
                    min_upcoming = number if min_upcoming is None else min(min_upcoming, number)
                    continue
                if at.replace(tzinfo=None) <= now:
                    aired = max(aired, number)
                else:
                    min_upcoming = number if min_upcoming is None else min(min_upcoming, number)
            if min_upcoming is not None:
                return max(aired, min_upcoming - 1)
    except Exception as error:
        _logger.debug("Aired episode lookup failed: %s", type(error).__name__)
    return None


async def _library_episodes(job, ids, parsed):
    if job["content_type"] == "movie":
        return [(1, 1)]
    if job["videos"]:
        # Specials (season 0) don't map onto the series' episode numbers, so they are not marked.
        return sorted({
            (1 if video["season"] is None else video["season"], video["episode"])
            for video in job["videos"] if video["season"] != 0
        })
    cached = get_user_anime_meta_status(
        job["uid"], kitsu_id=ids.kitsu_id, mal_id=ids.mal_id, anilist_id=ids.anilist_id, simkl_id=ids.simkl_id,
    ) or {}
    total = cached.get("total_episodes")
    if not (type(total) is int and total > 0):
        from app.routes.meta import fetch_anizp_metadata

        try:
            async with asyncio.timeout(5):
                if ids.mal_id or ids.anilist_id:
                    metadata = await fetch_anizp_metadata(anilist_id=ids.anilist_id, mal_id=ids.mal_id)
                    total = (metadata or {}).get("episodeCount")
                if not (type(total) is int and total > 0) and ids.kitsu_id:
                    from app.api.kitsu import get_episode_count

                    total = await get_episode_count(ids.kitsu_id)
        except TimeoutError:
            _logger.debug("Playback event episode count lookup timed out")
    if type(total) is int and total > 0:
        # A whole-show mark on an airing show covers the aired episodes only, never the announced total.
        cap = _aired_episode_cap(ids)
        if cap is not None:
            total = min(total, cap)
    return [(parsed.season or 1, total)] if type(total) is int and total > 0 else []


async def process_job(job):
    uid, kind = job["uid"], job["kind"]
    if kind in ("resume", "resume_clear"):
        from app.services import resume_sync

        try:
            retry = await (resume_sync.push_resume(job) if kind == "resume" else resume_sync.clear_resume(job))
        except Exception as error:
            _logger.warning("Resume sync job (%s) failed: %s", kind, type(error).__name__)
            retry = isinstance(error, resume_sync.RETRYABLE_ERRORS)
        if retry is not None:
            # Keep each app's result so a retry only redoes the app that failed.
            current = store.jobs.find_one({"_id": job["_id"]}, {"outcomes": 1}) or {}
            store.finish_job(job, current.get("outcomes") or {}, retry=bool(retry))
        return
    source = _JOB_SOURCES.get(kind, "events")
    previous = job["outcomes"]
    requested = _JOB_TRACKERS.get(kind, TRACKER_TOKENS.keys())
    if kind == "stop" and job["content_type"] == "movie":
        requested = TRACKER_TOKENS.keys()
    pending = {tracker for tracker in requested if previous.get(tracker) not in ("ok", "final")}
    outcomes = dict(previous)
    reported = {}
    deferred = {}
    user = None
    ids = _NO_IDS
    parsed = ParsedId(**job["parsed"])
    episode = parsed.episode
    episodes = []
    owner = None
    deadline = asyncio.timeout(25)

    def before_write(tracker, token):
        if not _job_is_current(job):
            raise EventWriteCancelled
        _authorized(uid, job["consent"], user, tracker, token)
        if asyncio.get_running_loop().time() >= deadline.when():
            raise TimeoutError

    def save(tracker, result):
        outcomes[tracker] = _classify(result)
        store.jobs.update_one(store.owned_job(job), {"$set": {f"outcomes.{tracker}": outcomes[tracker]}})

    try:
        try:
            async with deadline:
                user = store.active_user(uid, job["consent"])
                if not user or not _job_is_current(job):
                    store.finish_job(job, dict.fromkeys(requested, "final"), retry=False)
                    return
                if not pending:
                    store.finish_job(job, outcomes, retry=False)
                    return

                ids = ResolvedIds(**job["ids"]) if "ids" in job else await resolve_ids(parsed)
                if "ids" not in job:
                    store.jobs.update_one(store.owned_job(job), {"$set": {"ids": asdict(ids)}})
                title = _title_id(ids, parsed)
                lease_key = f"title_sync:{uid}:{title}"
                owner = claim_write_lease(lease_key)
                if owner is None:
                    deferred.update(dict.fromkeys(pending, TrackerResult("skipped", "busy")))
                else:
                    episodes = [(parsed.season or 1, episode)]
                    if kind == "library_watched":
                        episodes = await _library_episodes(job, ids, parsed)
                    if not episodes:
                        _logger.debug("Skipping whole-item watched event: episode count unknown")
                        reported.update(dict.fromkeys(pending, TrackerResult("skipped", "unknown episode count")))
                    else:
                        episode = max(number for _, number in episodes)
                        await _sync_job(job, user, parsed, ids, title, episodes, pending, source, before_write, reported)
        except Exception as error:
            if not isinstance(error, TimeoutError):
                _logger.warning("Playback event job failed: %s", type(error).__name__)
            reason = "timed out" if isinstance(error, TimeoutError) else type(error).__name__
            deferred.update({
                tracker: TrackerResult("fail", reason) for tracker in pending if tracker not in reported
            })

        results = reported | deferred
        if results and user and _job_is_current(job) and store.active_user(uid, job["consent"]):
            watched_kind = None
            if parsed.source == "kitsu" and parsed.season is None and episodes and all(season == 1 for season, _ in episodes):
                watched_kind = job["content_type"]
            record_sync_results(user, ids, episode, results, source=source, update_cache=True, watched_kind=watched_kind)
        for tracker, result in results.items():
            save(tracker, result)
        store.finish_job(job, outcomes, retry="retry" in outcomes.values())
    finally:
        if owner:
            try:
                release_write_lease(lease_key, owner)
            except Exception as error:
                _logger.warning("Could not release title sync lease: %s", type(error).__name__)


async def _sync_job(job, user, parsed, ids, title, episodes, pending, source, before_write, reported):
    uid, kind = job["uid"], job["kind"]
    library = kind == "library_watched"
    movie = job["content_type"] == "movie"
    kwargs = {
        "content_type": job["content_type"], "source": source, "before_write": before_write,
        "allow_rewatch": kind in ("stop", "fallback") and job["attempts"] == 0, "bookkeep": False,
    }

    def watch_key(episode, season=None):
        return _watch_key(uid, title, episode, season)

    def track_result(tracker, keys, result, *, watched=True, persist=True):
        if watched and _classify(result) == "ok" and result.reason != "playback saved" and _job_is_current(job):
            for key in keys:
                store.mark_tracker_done(key, uid, tracker)
        if persist:
            reported[tracker] = result

    if kind == "simkl_stop":
        key = watch_key(parsed.episode, parsed.season)
        above = reaches(job["current_time"], job["duration"], job["threshold"])
        if above and "simkl" in store.completed_trackers(key, store.utc_now()):
            result = TrackerResult("skipped", "watch already recorded")
        else:
            # This job writes only playback state for short stops.
            result = await sync_scrobble(user, ids, job, "stop", partial(before_write, "simkl"))
        if not above and result.status == "ok":
            result = TrackerResult("skipped", "previous watch confirmed")
        await sync_episode(
            user, ids, parsed.episode, trackers={"simkl"}, simkl_result=result,
            on_result=lambda tracker, outcome: track_result(
                tracker, [key], outcome, watched=above and outcome.status == "ok"
            ), **kwargs,
        )
        return

    if not library:
        episode = parsed.episode
        key = watch_key(episode, parsed.season)
        completed = store.completed_trackers(key, store.utc_now()) & pending
        for tracker in completed:
            track_result(tracker, [], TrackerResult("skipped", "already up to date"))
        selected = pending - completed
        if selected:
            # Keep history scoped to the movie stop (the series stop has its own Simkl job).
            await sync_episode(
                user, ids, episode, trackers=selected, season=parsed.season,
                on_result=lambda tracker, result: track_result(tracker, [key], result), **kwargs,
            )
        return

    highest_by_season = {}
    for season, episode in episodes:
        highest_by_season[season] = max(episode, highest_by_season.get(season, 0))
    count_pending = pending & _COUNT_TRACKERS
    count_results = {}
    for season, episode in highest_by_season.items():
        key = watch_key(episode, season)
        done = store.completed_trackers(key, store.utc_now()) & count_pending

        def record_count_result(tracker, result, key=key):
            track_result(tracker, [key], result, persist=False)
            prior = count_results.get(tracker)
            if prior is None or _classify(prior) != "retry":
                count_results[tracker] = result

        for tracker in done:
            count_results.setdefault(tracker, TrackerResult("skipped", "already up to date"))
        selected = count_pending - done
        if selected:
            await sync_episode(
                user, ids, episode, trackers=selected, season=season, on_result=record_count_result, **kwargs,
            )
    for tracker, result in count_results.items():
        track_result(tracker, [], result)

    if "simkl" in pending:
        remaining = [
            (season, episode) for season, episode in episodes
            if "simkl" not in store.completed_trackers(watch_key(episode, season), store.utc_now())
        ]
        if remaining:
            await sync_episode(
                user, ids, max(number for _, number in remaining), trackers={"simkl"},
                simkl_episodes=remaining if job["videos"] and not movie else None,
                on_result=lambda tracker, result: track_result(
                    tracker, {watch_key(number, season) for season, number in remaining}, result
                ), **kwargs,
            )
        else:
            track_result("simkl", [], TrackerResult("skipped", "already up to date"))


def _enqueue_recoveries():
    now = store.utc_now()
    candidates = store.sessions.find(
        {"state": {"$in": ["playing", "paused"]}, "recoverable_at": {"$lte": now}},
    ).sort("recoverable_at", 1).limit(50)
    for played in candidates:
        uid, consent = played["uid"], played.get("consent")
        user = store.active_user(uid, consent)
        threshold = tracking_threshold(user.get("tracking_events_threshold")) if user else DEFAULT_TRACKING_THRESHOLD
        if user and reaches(played["current_time"], played["duration"], max(90, threshold)):
            store.enqueue(
                uid, played["video"], played["revision"], "recovery", consent, now=now,
                parsed=played["parsed"], content_type=played["content_type"], session_revision=played["revision"],
            )
        store.sessions.update_one(
            {"_id": played["_id"], "revision": played["revision"]}, {"$unset": {"recoverable_at": ""}}
        )


async def sweep_event_jobs():
    loop = asyncio.get_running_loop()
    while True:
        next_pass = loop.time() + 30
        try:
            await asyncio.to_thread(_enqueue_recoveries)
            for _ in range(50):
                job = await asyncio.to_thread(store.claim_job)
                if job is None:
                    break
                await process_job(job)
        except Exception as error:
            _logger.warning("Playback event sweep failed: %s", type(error).__name__)
        await asyncio.sleep(max(0, next_pass - loop.time()))

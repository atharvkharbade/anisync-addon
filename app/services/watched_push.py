"""Durably schedule opt-in watched imports and tracker updates."""

import asyncio
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from secrets import token_hex
from time import monotonic

from app.api import anilist, stremio
from app.lib.log import get_logger
from app.services import nuvio_watched_push, stremio_watched_push
from app.services.db.playback_grants import PROVIDERS, LinkConflict, account_lock, exact_user, expire, grants, selector
from app.services.db.watched_push_state import (
    checkpoint,
    clear_completed_marked,
    consent_scope,
    read_completed_marked,
    read_state,
)
from app.services.db.write_leases import claim_write_lease, release_write_lease, renew_write_lease
from app.services.episode_skip import effective_skip_options
from app.services.recommendations.history import _date, _id, fetch_tracker_shows
from app.services.watched_titles import MAX_EPISODES, PushResult, pending_titles, project_watched_titles, warm_metadata
from config import Config

logger = get_logger("sync")
POLL_INTERVAL = timedelta(hours=12)
MIN_INTERVAL = timedelta(minutes=30)
# A single-show update only touches that show, so it may follow the previous run closely.
EVENT_GAP = timedelta(seconds=20)
# A run that stopped only because work is left over (shows still being fetched, a per-run write cap)
# made progress: it continues after this pause instead of backing off like a failure.
CONTINUE_AFTER = timedelta(minutes=5)
UNFINISHED_ONLY = frozenset({
    "metadata_pending", "nuvio_write_limit", "stremio_create_limit",
    "titles_deferred", "event_gap", "episode_filter", "stremio_foreign",
})
RESYNC_INTERVAL = timedelta(minutes=10)
LEASE_SECONDS = 180
RUN_SECONDS = 120
# Reading a whole Nuvio history gets its own time, whatever kind of run needs it.
FULL_READ_SECONDS = 360
READ_BEAT = 15
# A history that couldn't be read is tried again after this; until then runs use the saved copy, if any.
READ_AGAIN_AFTER = timedelta(hours=24)
READ_LIMITS = ("nuvio_history_too_long", "nuvio_read_timeout")
_ENGINES = {"stremio": stremio_watched_push.push, "nuvio": nuvio_watched_push.push}
_workers: dict[tuple[str, str], asyncio.Task] = {}
_event_tasks: set[asyncio.Task] = set()


class _LongRead:
    """Time, lease and progress for a full history read, which may outlast a normal run."""

    def __init__(self, clock: asyncio.Timeout, beat: Callable[[], None]):
        self._clock = clock
        self._beat = beat
        self._left: float | None = None
        self._ends = self._next_beat = 0.0

    def restart(self) -> None:
        now = asyncio.get_running_loop().time()
        if self._left is None:
            self._left = max(0.0, (self._clock.when() or now) - now)
        self._ends = now + FULL_READ_SECONDS
        # The read stops itself when its time is up; the run's own limit is only a safety net behind it.
        self._clock.reschedule(self._ends + 60)
        self._next_beat = now + READ_BEAT
        self._beat()

    def tick(self) -> bool:
        now = asyncio.get_running_loop().time()
        if now >= self._ends:
            return False
        if now >= self._next_beat:
            self._next_beat = now + READ_BEAT
            self._beat()
        return True

    def done(self) -> None:
        """Back to a normal run, with the time it had left."""
        if self._left is not None:
            self._clock.reschedule(asyncio.get_running_loop().time() + self._left)
            self._left = None


def available(provider: str) -> bool:
    return provider == "stremio" or (provider == "nuvio" and Config.NUVIO_WATCHED_SYNC_ENABLED)


def _ready(now: datetime) -> dict:
    return {
        "watched_sync_enabled": True, "expired": {"$ne": True},
        "$or": [
            {"watched_due_at": {"$lte": now}},
            {"watched_due_at": {"$exists": False}, "watched_poll_at": {"$lte": now}},
        ],
    }


def _start(uid: str, provider: str) -> None:
    key = (uid, provider)
    if key not in _workers and len(_workers) < 40:
        task = asyncio.create_task(run(uid, provider))
        _workers[key] = task
        task.add_done_callback(lambda _: _workers.pop(key, None))


def _progress_doc(
    state: str, stage: str, request_id: str | None, processed: int, total: int, result: PushResult | None = None
) -> dict:
    skipped = (
        result.skipped_foreign + result.skipped_conflicts + len(result.skipped_hidden_episodes)
    ) if result else 0
    return {
        "state": state,
        "stage": stage,
        "request": request_id,
        "processed": max(0, int(processed)),
        "total": max(0, int(total)),
        "written": int(result.written) if result else 0,
        "skipped": int(skipped),
        "updated_at": datetime.now(UTC),
    }


def fresh_progress(grant: dict, now: datetime | None = None) -> dict | None:
    prog = grant.get("watched_sync_progress")
    if isinstance(prog, dict) and prog.get("state") in ("queued", "running"):
        updated_at = _date(prog.get("updated_at"))
        current = now or datetime.now(UTC)
        if updated_at and updated_at + timedelta(minutes=5) > current:
            return prog
    return None


def get_sync_status(provider: str, grant: dict) -> dict:
    now = datetime.now(UTC)
    prog = fresh_progress(grant, now)
    progress = None
    if prog:
        total = max(0, int(prog.get("total") or 0))
        processed = max(0, int(prog.get("processed") or 0))
        percent = min(100, round(processed * 100 / total)) if total > 0 else 0
        progress = {
            "state": prog["state"],
            "stage": prog.get("stage") or prog["state"],
            "processed": processed,
            "total": total,
            "percent": percent,
            "written": max(0, int(prog.get("written") or 0)),
            "skipped": max(0, int(prog.get("skipped") or 0)),
        }
    synced_at = _date(grant.get("watched_synced_at"))
    counts = grant.get("watched_sync_counts") or {}
    last = None
    if synced_at:
        updated_titles = counts.get("titles_updated")
        if updated_titles is None and provider == "stremio":
            updated_titles = counts.get("written")
        raw_items = grant.get("watched_sync_items")
        items = None
        if isinstance(raw_items, dict) and any(k in raw_items for k in ("checked", "updated", "skipped")):
            items = {
                "checked": list(raw_items.get("checked") or []),
                "updated": list(raw_items.get("updated") or []),
                "skipped": list(raw_items.get("skipped") or []),
            }
        last = {
            "synced_at": synced_at.isoformat(),
            "status": grant.get("watched_sync_status") or "ok",
            "reason": grant.get("watched_sync_reason"),
            "counts": {
                "titles": int(counts.get("titles") or 0),
                "written": int(counts.get("written") or 0),
                "titles_updated": int(updated_titles) if updated_titles is not None else None,
                "skipped_foreign": int(counts.get("skipped_foreign") or 0),
                "skipped_conflicts": int(counts.get("skipped_conflicts") or 0),
                "skipped_hidden_episodes": int(counts.get("skipped_hidden_episodes") or 0),
            },
            "items": items,
        }
    return {
        "ok": True,
        "provider": provider,
        "available": available(provider),
        "enabled": grant.get("watched_sync_enabled") is True,
        "expired": bool(grant.get("expired")),
        "progress": progress,
        "last": last,
    }


def set_preference(provider: str, grant: dict, enabled: bool) -> bool:
    if (grant.get("watched_sync_enabled") is True) == enabled:
        return False
    now = datetime.now(UTC)
    fields = {"watched_sync_enabled": enabled, "watched_consent": token_hex(16)}
    update = {"$set": fields}
    if enabled:
        if not grant.get("watched_started"):
            fields.update(watched_full=token_hex(16), watched_started=True)
            update["$unset"] = {"watched_full_after": ""}
        request_id = token_hex(16)
        fields.update(
            watched_request=request_id,
            watched_due_at=now,
            watched_poll_at=now,
            watched_sync_progress=_progress_doc("queued", "queued", request_id, 0, 0),
        )
    else:
        update["$unset"] = dict.fromkeys((
            "watched_due_at", "watched_poll_at", "watched_request", "watched_events",
            "watched_bypass", "watched_failures", "watched_sync_progress", "watched_full_after",
            "watched_read_after", "watched_sync_reason",
        ), "")
    if not grants(provider).update_one(selector(grant), update).matched_count:
        raise LinkConflict()
    return enabled


def request_full(provider: str, grant: dict) -> bool:
    now = datetime.now(UTC)
    last = _date(grant.get("watched_resync_at"))
    if last and last + RESYNC_INTERVAL > now:
        return False
    request_id = token_hex(16)
    if not grants(provider).update_one(consent_scope(grant), {"$set": {
        "watched_full": token_hex(16), "watched_request": request_id, "watched_resync_at": now,
        "watched_due_at": now, "watched_bypass": True,
        "watched_sync_progress": _progress_doc("queued", "queued", request_id, 0, 0),
    }, "$unset": {"watched_full_after": "", "watched_read_after": "", "watched_sync_reason": ""}}).matched_count:
        raise LinkConflict()
    return True


def start_requested(uid: str, provider: str) -> None:
    if available(provider):
        _start(uid, provider)


def _queue_episode(uid: str, row: dict) -> list[str]:
    now = datetime.now(UTC)
    scheduled = []
    with account_lock(uid):
        for provider in PROVIDERS:
            if not available(provider):
                continue
            collection = grants(provider)
            grant = collection.find_one({"_id": uid, "watched_sync_enabled": True, "expired": {"$ne": True}})
            if not grant:
                continue
            previous = (grant.get("watched_events") or {}).get(row["kitsu_id"], {})
            if previous.get("progress", 0) > row["progress"] or (
                previous.get("progress") == row["progress"] and previous.get("contiguous") and not row["contiguous"]
            ):
                continue
            update = {"$set": {
                f"watched_events.{row['kitsu_id']}": row,
            }}
            # Outside a failure backoff the show goes out now; during one it waits like everything else.
            if not grant.get("watched_due_at") or not grant.get("watched_failures"):
                update["$set"]["watched_due_at"] = now
            if collection.update_one(consent_scope(grant), update).matched_count:
                scheduled.append(provider)
    return scheduled


async def _enqueue_episode(uid: str, row: dict) -> None:
    try:
        for provider in await asyncio.to_thread(_queue_episode, uid, row):
            _start(uid, provider)
    except Exception as error:
        logger.warning("Could not schedule watched sync: %s", type(error).__name__)


def request_episode_sync(uid: str, ids, episode: int, *, kind: str, title: str | None, contiguous: bool) -> None:
    if (
        not _id(ids.kitsu_id) or type(episode) is not int or not 0 < episode <= MAX_EPISODES
        or kind not in ("series", "anime", "movie") or len(_event_tasks) >= 200
    ):
        return
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        return
    task = loop.create_task(_enqueue_episode(uid, {
        "kitsu_id": _id(ids.kitsu_id), "mal_id": _id(ids.mal_id), "anilist_id": _id(ids.anilist_id),
        "simkl_id": _id(ids.simkl_id), "title": title[:300] if title else None, "progress": episode,
        "expected_kind": "series" if kind == "anime" else kind,
        "tracker_completed": kind == "movie", "contiguous": contiguous or kind == "movie",
        "updated_at": datetime.now(UTC), "token": token_hex(16),
    }))
    _event_tasks.add(task)
    task.add_done_callback(_event_tasks.discard)


def _check_write(provider: str, grant: dict, key: str, owner: str) -> None:
    scope = consent_scope(grant)
    if full := grant.get("watched_full"):
        scope["watched_full"] = full
    if (
        not available(provider) or not renew_write_lease(key, owner, LEASE_SECONDS)
        or not grants(provider).find_one(scope, {"_id": 1})
    ):
        raise LinkConflict()


async def _sync(
    provider: str, grant: dict, mode: str, result: PushResult, before_write, *, on_progress=None, clock=None
) -> None:
    uid = grant["_id"]
    user = exact_user(uid)
    if not user or user.get("is_guest"):
        raise LinkConflict()
    import_token = grant.get("watched_full") if mode == "full" else None
    saved = read_state(provider, grant, import_token)
    completed_marked = read_completed_marked(provider, grant)
    history_complete = False
    if mode == "events":
        rows = []
        for kitsu_id, event in grant.get("watched_events", {}).items():
            previous = saved.get(kitsu_id, 0)
            if event["contiguous"] or (type(previous) is int and event["progress"] <= previous + 1):
                rows.append(event)
            else:
                result.partial = True
                result.reasons.add("event_gap")
    else:
        history = await fetch_tracker_shows(user, uid)
        history_complete = bool(history.complete)
        if not history_complete:
            result.partial = result.retry = True
            if history.simkl_paused_until is not None:
                result.reasons.add("simkl_paused")
                result.simkl_paused_until = history.simkl_paused_until
            else:
                result.reasons.add("history_incomplete")
        for conflict in history.conflicts:
            result.record_conflict(conflict["title"], conflict.get("ids_text", ""))
        if history.conflicts:
            result.partial = True
            result.reasons.add(f"id_conflict:{len(history.conflicts)}")
        rows = list(history.values())
    if await warm_metadata(user, rows):
        result.partial = result.retry = True
        result.reasons.add("metadata_pending")
    titles, deferred = project_watched_titles(user, rows)
    result.partial |= bool(deferred)
    if deferred:
        result.reasons.add(f"titles_deferred:{deferred}")
    if history_complete and not deferred and completed_marked:
        still_completed = {t.kitsu_id for t in titles if t.needs_completed_mark}
        cleared = completed_marked - still_completed
        if cleared:
            clear_completed_marked(provider, grant, cleared)
            completed_marked -= cleared
    pending = pending_titles(titles, saved, completed_marked)
    result.titles = len(pending)
    if on_progress:
        on_progress("pushing", 0, result.titles, result)
    engine_options = {"completed_marked": completed_marked}
    if provider == "nuvio":
        # Re-sync and first connect read Nuvio's whole history once; other runs read only what changed.
        read_after = _date(grant.get("watched_read_after"))
        engine_options.update(
            resync=import_token,
            allow_full=mode == "full" or not (read_after and read_after > datetime.now(UTC)),
        )
        if clock:
            request = {**consent_scope(grant), "watched_request": grant.get("watched_request")}

            def beat():
                before_write()
                # A re-sync asked for meanwhile reads everything itself, so it doesn't wait for this one.
                if not grants(provider).find_one(request, {"_id": 1}):
                    raise LinkConflict()
                if on_progress:
                    on_progress("reading", 0, 0, result)

            engine_options["long_read"] = _LongRead(clock, beat)
    guard = before_write
    if provider == "stremio":
        options = effective_skip_options(user)
        engine_options["options"] = options
        if not options.any and any(title.kind == "series" for title, _ in pending):
            def guard():
                before_write()
                if effective_skip_options(exact_user(uid)).any:
                    raise LinkConflict()

    seen_confirmed: set[str] = set()

    def save(confirmed):
        guard()
        checkpoint(provider, grant, import_token, confirmed)
        if on_progress and result.titles:
            seen_confirmed.update(confirmed)
            processed = min(
                result.titles,
                len(seen_confirmed) + result.skipped_foreign + len(result.skipped_hidden_episodes),
            )
            on_progress("pushing", processed, result.titles, result)

    def save_completed(marked: set[str]):
        guard()
        checkpoint(provider, grant, import_token, {}, completed_marked=marked)
        if on_progress and result.titles:
            seen_confirmed.update(marked)
            processed = min(
                result.titles,
                len(seen_confirmed) + result.skipped_foreign + len(result.skipped_hidden_episodes),
            )
            on_progress("pushing", processed, result.titles, result)

    engine_options["mark_completed"] = save_completed

    await _ENGINES[provider](grant, pending, before_write=guard, checkpoint=save, result=result, **engine_options)


def _finish(provider: str, grant: dict, mode: str, result: PushResult, status: str) -> None:
    now = datetime.now(UTC)
    uid = grant["_id"]
    collection = grants(provider)
    scope = consent_scope(grant)
    with account_lock(uid):
        current = collection.find_one(scope)
        if not current:
            return
        fields = {
            "watched_synced_at": now, "watched_sync_status": status,
            "watched_sync_counts": {
                "written": result.written, "titles_updated": result.titles_updated,
                "skipped_foreign": result.skipped_foreign, "titles": result.titles,
            },
            "watched_sync_items": result.items_payload(),
        }
        if result.skipped_conflicts:
            fields["watched_sync_counts"]["skipped_conflicts"] = result.skipped_conflicts
        if result.skipped_hidden_episodes:
            fields["watched_sync_counts"]["skipped_hidden_episodes"] = len(result.skipped_hidden_episodes)
        unset = {}
        if mode == "events" and not result.retry:
            for kitsu_id, entry in grant.get("watched_events", {}).items():
                if kitsu_id in result.skipped_hidden_episodes:
                    continue
                if current.get("watched_events", {}).get(kitsu_id, {}).get("token") == entry["token"]:
                    unset[f"watched_events.{kitsu_id}"] = ""
        limit = next((reason for reason in READ_LIMITS if reason in result.reasons), None)
        waiting = "nuvio_history_waiting" in result.reasons
        if result.history_read or (mode == "full" and not result.retry):
            unset["watched_sync_reason"] = ""
        if mode == "full" and not result.retry:
            unset["watched_read_after"] = ""
        if current.get("watched_request") == grant.get("watched_request"):
            unset["watched_sync_progress"] = ""
            others = {reason.split(":", 1)[0] for reason in result.reasons} - {"simkl_paused"}
            if limit or waiting:
                # Trying again soon would only fail again, so the next full read waits a day.
                read_after = _date(current.get("watched_read_after"))
                if limit or not read_after or read_after <= now:
                    read_after = now + READ_AGAIN_AFTER
                unset["watched_failures"] = ""
                fields.update(watched_read_after=read_after, watched_poll_at=read_after, watched_due_at=read_after)
                if limit:
                    fields["watched_sync_reason"] = limit
                if current.get("watched_full"):
                    fields["watched_full_after"] = read_after
                if limit and mode == "full":
                    # A saved copy from before can still be brought up to date and used.
                    fields.update(
                        watched_poll_at=now, watched_due_at=now, watched_bypass=True,
                        # Keeps an open page watching until that run has said how it went.
                        watched_sync_progress=_progress_doc("queued", "queued", current.get("watched_request"), 0, 0),
                    )
                    unset.pop("watched_sync_progress")
            elif result.retry and "simkl_paused" in result.reasons and others <= UNFINISHED_ONLY:
                pause_at = (
                    datetime.fromtimestamp(result.simkl_paused_until, UTC)
                    if isinstance(result.simkl_paused_until, (int, float))
                    else now + timedelta(minutes=15)
                )
                if pause_at <= now:
                    pause_at = now + timedelta(minutes=15)
                unset["watched_failures"] = ""
                # Simkl is read again once its pause ends; nothing here counts as a failure.
                if others:
                    # Other work is still left over: carry on with it soon in the same mode.
                    fields.update(watched_due_at=now + CONTINUE_AFTER, watched_bypass=True)
                else:
                    if mode == "full":
                        # Keep the re-sync for when Simkl is back; new episodes still push meanwhile.
                        fields["watched_full_after"] = pause_at
                    else:
                        fields["watched_poll_at"] = pause_at
                    remaining_events = {
                        key for key in current.get("watched_events", {}) if f"watched_events.{key}" not in unset
                    }
                    if remaining_events - result.skipped_hidden_episodes:
                        fields["watched_due_at"] = now
                    else:
                        fields["watched_due_at"] = pause_at
            elif result.retry and result.reasons and all(
                reason.split(":", 1)[0] in UNFINISHED_ONLY for reason in result.reasons
            ):
                unset["watched_failures"] = ""
                fields.update(watched_due_at=now + CONTINUE_AFTER, watched_bypass=True)
            elif result.retry:
                attempts = 1 if result.written else min(5, (current.get("watched_failures") or 0) + 1)
                fields.update(
                    watched_failures=attempts,
                    watched_due_at=now + min(timedelta(hours=6), MIN_INTERVAL * (2 ** (attempts - 1))),
                )
            else:
                unset["watched_failures"] = ""
                if mode == "full":
                    unset["watched_full"] = ""
                    unset["watched_full_after"] = ""
                if mode in ("full", "poll"):
                    fields["watched_poll_at"] = now + POLL_INTERVAL
                remaining_events = {
                    key for key in current.get("watched_events", {}) if f"watched_events.{key}" not in unset
                }
                if remaining_events - result.skipped_hidden_episodes:
                    fields["watched_due_at"] = now
                elif remaining_events:
                    fields["watched_due_at"] = now + POLL_INTERVAL
                else:
                    unset["watched_due_at"] = ""
        full_after = fields.get("watched_full_after") or _date(current.get("watched_full_after"))
        if (
            current.get("watched_full") and "watched_full" not in unset and full_after
            and (full_after > now or mode != "full")
        ):
            # A re-sync waiting on Simkl must still be woken up when the pause ends. Once it has
            # ended, a failing full run keeps its own retry delay.
            if "watched_due_at" in unset:
                due = None
            else:
                due = fields.get("watched_due_at") or _date(current.get("watched_due_at"))
            if due is None or due > full_after:
                fields["watched_due_at"] = full_after
                unset.pop("watched_due_at", None)
        update = {"$set": fields}
        if unset:
            update["$unset"] = unset
        collection.update_one(scope, update)


def _pick_mode(grant: dict, now: datetime) -> str:
    poll_at = _date(grant.get("watched_poll_at"))
    full_after = _date(grant.get("watched_full_after"))
    # A re-sync waiting on a Simkl pause lets event and poll runs go first.
    if grant.get("watched_full") and not (full_after and full_after > now):
        return "full"
    return "poll" if poll_at and poll_at <= now else "events"


async def _run_claimed(uid: str, provider: str, key: str, owner: str) -> None:
    now = datetime.now(UTC)
    collection = grants(provider)
    grant = collection.find_one({"_id": uid, **_ready(now)})
    if not grant:
        return
    request = {**consent_scope(grant), "watched_request": grant.get("watched_request")}
    last = _date(grant.get("watched_attempted_at"))
    mode = _pick_mode(grant, now)
    gap = EVENT_GAP if mode == "events" and not grant.get("watched_failures") else MIN_INTERVAL
    if not grant.get("watched_bypass") and last and last + gap > now:
        collection.update_one(
            request,
            {"$set": {"watched_due_at": last + gap}, "$unset": {"watched_sync_progress": ""}},
        )
        return
    if not collection.update_one(request, {
        "$set": {
            "watched_attempted_at": now,
            "watched_sync_progress": _progress_doc("running", "fetching", grant.get("watched_request"), 0, 0),
        },
        "$unset": {"watched_bypass": ""},
    }).matched_count:
        return
    result = PushResult()
    status = "ok"
    started = monotonic()
    loop = asyncio.get_running_loop()
    clock = asyncio.timeout_at(loop.time() + RUN_SECONDS)

    def before_write():
        _check_write(provider, grant, key, owner)
        if loop.time() >= clock.when():
            raise TimeoutError()

    def report_progress(stage: str, processed: int, total: int, current_result: PushResult) -> None:
        try:
            collection.update_one(request, {
                "$set": {
                    "watched_sync_progress": _progress_doc(
                        "running", stage, grant.get("watched_request"), processed, total, current_result,
                    ),
                },
            })
        except Exception:
            pass

    try:
        async with clock:
            await _sync(provider, grant, mode, result, before_write, on_progress=report_progress, clock=clock)
        if result.partial:
            status = "partial"
    except LinkConflict:
        return
    except stremio.InvalidKey:
        if provider == "stremio":
            from app.services.stremio_renewal import RenewalUnavailable, renew_stremio_session
            try:
                new_key = await renew_stremio_session(grant)
            except RenewalUnavailable:
                result.retry = True
                result.reasons.add("renewal_unavailable")
                status = "partial" if result.written else "failed"
            else:
                if new_key:
                    result = result.carry_writes()
                    status = "ok"
                    # The retry handles errors like the first attempt: only a rejected key is terminal.
                    try:
                        async with asyncio.timeout_at(clock.when()):
                            await _sync(provider, grant, mode, result, before_write, on_progress=report_progress)
                        if result.partial:
                            status = "partial"
                    except LinkConflict:
                        return
                    except stremio.InvalidKey:
                        result.retry = False
                        result.reasons.add("invalid_key")
                        status = "failed"
                    except (TimeoutError, anilist.AnilistRecommendationDeferred) as error:
                        result.retry = True
                        result.reasons.add(f"timeout:{type(error).__name__}")
                        status = "partial"
                    except Exception as error:
                        result.retry = True
                        result.reasons.add(f"error:{type(error).__name__}")
                        status = "partial" if result.written else "failed"
                else:
                    result.retry = False
                    result.reasons.add("invalid_key")
                    status = "failed"
        else:
            result.retry = False
            result.reasons.add("invalid_key")
            status = "failed"
    except (TimeoutError, anilist.AnilistRecommendationDeferred) as error:
        result.retry = True
        result.reasons.add(f"timeout:{type(error).__name__}")
        status = "partial"
    except Exception as error:
        result.retry = True
        result.reasons.add(f"error:{type(error).__name__}")
        status = "partial" if result.written else "failed"
    if not renew_write_lease(key, owner, LEASE_SECONDS):
        return
    _finish(provider, grant, mode, result, status)
    if status == "failed" and not result.retry:
        expire(provider, grant)
    logger.info(
        "Watched sync provider=%s uid_ref=%s status=%s titles=%d written=%d skipped_foreign=%d skipped_conflicts=%d skipped_hidden_episodes=%d duration_ms=%d reasons=%s",
        provider, uid.removeprefix("stremio_").removeprefix("nuvio_")[:4], status,
        result.titles, result.written, result.skipped_foreign, result.skipped_conflicts, len(result.skipped_hidden_episodes),
        (monotonic() - started) * 1000, ",".join(sorted(result.reasons)) or "-",
    )


async def run(uid: str, provider: str) -> None:
    if not available(provider):
        return
    key = f"watched-push:{provider}:{uid}"
    owner = None
    try:
        owner = claim_write_lease(key, duration=LEASE_SECONDS)
        if owner:
            await _run_claimed(uid, provider, key, owner)
    except LinkConflict:
        # Stremio's and Nuvio's runs for one account can start together; the one that misses the account
        # lock stays due and the next sweep (30 s) runs it.
        logger.info("Watched sync provider=%s busy with another update; retrying shortly", provider)
    except Exception as error:
        logger.warning("Watched sync worker failed: %s", type(error).__name__)
    finally:
        if owner:
            try:
                release_write_lease(key, owner)
            except Exception as error:
                logger.warning("Watched sync lease release failed: %s", type(error).__name__)


async def sweep_watched_pushes() -> None:
    while True:
        await asyncio.sleep(30)
        for provider in PROVIDERS:
            if available(provider):
                try:
                    due = grants(provider).find(_ready(datetime.now(UTC)), {"_id": 1}).sort("watched_due_at", 1).limit(20)
                    for row in due:
                        _start(row["_id"], provider)
                except Exception as error:
                    logger.warning("Watched sync sweep failed: %s", type(error).__name__)


async def stop_watched_pushes() -> None:
    tasks = tuple(_workers.values()) + tuple(_event_tasks)
    for task in tasks:
        task.cancel()
    if tasks:
        await asyncio.gather(*tasks, return_exceptions=True)

import random
import re
import time
from datetime import UTC, datetime, timedelta
from secrets import token_hex

from pymongo import ReturnDocument
from pymongo.errors import DuplicateKeyError

from .connection import db, users_collection

sessions = db.get_collection("player_sessions")
jobs = db.get_collection("event_jobs")
episode_syncs = db.get_collection("episode_syncs")
resume_writes = db.get_collection("resume_writes")
DAY = timedelta(days=1)
WATCH_WINDOW = timedelta(hours=12)
JOB_CLAIM = timedelta(seconds=90)
RETRY_DELAYS = (2, 5, 15)
PLAYER_TRIES = 8


class PlayerSessionBusy(RuntimeError):
    """Too many events for one episode arrived at once to save this one."""


def utc_now() -> datetime:
    # PyMongo returns naive UTC dates with this repo's client.
    return datetime.now(UTC).replace(tzinfo=None)


def tracking_events_enabled(user: dict | None) -> bool:
    if not user or user.get("is_guest"):
        return False
    # Existing accounts that never chose stay off; new accounts are created with it on.
    return user.get("tracking_events_enabled") is True


def active_user(uid: str, consent: str | None) -> dict | None:
    return users_collection.find_one(
        {
            "uid": uid,
            "is_guest": {"$ne": True},
            "tracking_events_enabled": True,
            "tracking_events_revision": consent,
        }
    )


def clear_user_events(uid, consent) -> None:
    query = {"uid": uid, "consent": consent}
    sessions.delete_many(query)
    jobs.delete_many(query)


def enqueue(uid, video, generation, kind, consent, *, now, due_at=None, **data) -> str:
    key = f"{uid}:{video}:{generation}:{kind}"
    record = {
        "uid": uid, "video": video, "generation": generation, "kind": kind,
        "consent": consent, "state": "pending", "attempts": 0, "outcomes": {},
        "created_at": now, "due_at": due_at or now, "purge_at": now + 2 * DAY, **data,
    }
    query = {"fallback_key": data["fallback_key"]} if kind == "fallback" else {"_id": key}
    try:
        jobs.update_one(query, {"$setOnInsert": {"_id": key, **record}}, upsert=True)
    except DuplicateKeyError:
        # A concurrent enqueue won the same idempotent intent.
        pass
    return key


def player_updated(uid, video, consent, since) -> bool:
    return sessions.find_one(
        {"_id": f"{uid}:{video}", "consent": consent, "updated_at": {"$gte": since}}, {"_id": 1}
    ) is not None


def enqueue_fallback(uid, video, consent, parsed, content_type, now) -> None:
    if player_updated(uid, video, consent, now - timedelta(minutes=10)):
        return
    enqueue(
        uid, video, token_hex(12), "fallback", consent, now=now, due_at=now + timedelta(seconds=120),
        parsed=parsed, content_type=content_type, fallback_key=_fallback_key(uid, video, consent),
    )


def _fallback_key(uid, video, consent) -> str:
    return f"{uid}:{video}:{consent or 'subtitle'}"


def cancel_fallback(uid, video, consent) -> None:
    jobs.delete_one({"fallback_key": _fallback_key(uid, video, consent)})


def _resume_key(uid, video, consent) -> str:
    return f"{uid}:{video}:{consent}"


def has_resume_target(uid: str) -> bool:
    from .playback_grants import PROVIDERS, grants

    return any(
        grants(provider).find_one({"_id": uid, "expired": {"$ne": True}, "resume_sync_enabled": True}, {"_id": 1})
        for provider in PROVIDERS
    )


def enqueue_resume(uid, video, consent, *, due_at, event_at, parsed, content_type, now=None) -> None:
    now = now or utc_now()
    resume_key = _resume_key(uid, video, consent)
    key = f"{uid}:{video}:{token_hex(12)}:resume"
    on_insert = {
        "_id": key, "uid": uid, "video": video, "generation": token_hex(12),
        "kind": "resume", "consent": consent, "state": "pending",
        "created_at": now, "resume_key": resume_key,
    }
    on_set = {
        "due_at": due_at, "event_at": event_at, "parsed": parsed,
        "content_type": content_type, "purge_at": now + 2 * DAY,
        "attempts": 0, "outcomes": {}, "post_write_requeued": False,
    }
    try:
        jobs.update_one(
            {"resume_key": resume_key, "state": "pending"},
            {"$set": on_set, "$setOnInsert": on_insert},
            upsert=True,
        )
    except DuplicateKeyError:
        pass


def bump_resume(uid, video, consent, due_at) -> None:
    jobs.update_one({"resume_key": _resume_key(uid, video, consent), "state": "pending"}, {"$set": {"due_at": due_at}})


def cancel_resume(uid, video, consent) -> None:
    jobs.delete_one({"resume_key": _resume_key(uid, video, consent), "state": "pending"})


def cancel_show_resumes(uid, show_prefix, consent) -> None:
    jobs.delete_many({
        "uid": uid, "consent": consent, "kind": "resume", "state": "pending",
        "video": {"$regex": f"^{re.escape(show_prefix)}:"},
    })


def update_player(uid, video, consent, action, position, duration, parsed, content_type, threshold, now):
    key = f"{uid}:{video}"
    for attempt in range(PLAYER_TRIES + 1):
        if attempt:
            # Events that arrive together would otherwise keep colliding.
            time.sleep(random.uniform(0.001, 0.005 * 2 ** min(attempt, 4)))
        current = sessions.find_one({"_id": key})
        same_consent = current and current.get("consent") == consent
        outdated = same_consent and current["updated_at"] > now
        if same_consent and action != "stop" and (outdated or attempt == PLAYER_TRIES):
            # A newer event is already saved, or this one kept losing to others. Only a stop must never be dropped.
            if outdated and duration and not current["duration"] and current["state"] != "stopped":
                # It still brings the duration the newer one lacked; nothing else of it is kept.
                merged = {**current, "duration": duration, "revision": token_hex(12)}
                if current["current_time"] * 100 >= duration * 90:
                    merged["recoverable_at"] = now + timedelta(minutes=30)
                if not sessions.replace_one({"_id": key, "revision": current["revision"]}, merged).matched_count \
                        and attempt < PLAYER_TRIES:
                    continue
            return None, False
        if same_consent and current["state"] == "stopped" and action != "start":
            return (current if action == "stop" else None), False

        new_play = not same_consent or current["state"] == "stopped"
        old_duration = 0 if new_play else current["duration"]
        duration_ms = duration or old_duration
        revision = token_hex(12)
        state = {"start": "playing", "pause": "paused", "stop": "stopped"}[action]
        updated = {
            "uid": uid, "video": video, "consent": consent, "parsed": parsed, "content_type": content_type,
            "revision": revision, "generation": revision if new_play else current["generation"],
            "state": state, "current_time": position, "duration": duration_ms,
            "updated_at": max(now, current["updated_at"]) if same_consent else now,
            "threshold": threshold, "purge_at": now + DAY,
        }
        changed_state = new_play or current["state"] != state
        if state != "stopped":
            if duration_ms and position * 100 >= duration_ms * 90:
                updated["recoverable_at"] = now + timedelta(minutes=30)
            last_mirror = None if new_play else current.get("mirrored_at")
            # A zero-duration start can be followed by a usable start sample.
            needs_mirror = new_play or current.get("mirror_state") != state
            if duration_ms and needs_mirror and (not last_mirror or now - last_mirror >= timedelta(seconds=20)):
                updated["mirrored_at"] = now
                updated["mirror_state"] = state
            elif last_mirror:
                updated["mirrored_at"] = last_mirror
                updated["mirror_state"] = current["mirror_state"]
        if current:
            result = sessions.replace_one({"_id": key, "revision": current["revision"]}, updated)
            if result.matched_count:
                return updated, changed_state or updated.get("mirrored_at") == now
        else:
            try:
                sessions.insert_one({"_id": key, **updated})
                return updated, True
            except DuplicateKeyError:
                pass
    raise PlayerSessionBusy(action)


def claim_job(job_id: str | None = None) -> dict | None:
    now = utc_now()
    query = {
        "$or": [
            {"state": "pending", "due_at": {"$lte": now}},
            {"state": "claimed", "claim_until": {"$lte": now}},
        ]
    }
    if job_id is not None:
        query["_id"] = job_id
    return jobs.find_one_and_update(
        query,
        {"$set": {"state": "claimed", "owner": token_hex(16), "claim_until": now + JOB_CLAIM}},
        sort=[("due_at", 1)],
        return_document=ReturnDocument.AFTER,
    )


def owned_job(job: dict) -> dict:
    return {"_id": job["_id"], "state": "claimed", "owner": job["owner"], "claim_until": {"$gt": utc_now()}}


def finish_job(job: dict, outcomes: dict, *, retry: bool) -> None:
    now = utc_now()
    attempts = job["attempts"] + 1
    updates = {"outcomes": outcomes, "attempts": attempts}
    unset = {"owner": "", "claim_until": ""}
    if retry and attempts <= len(RETRY_DELAYS):
        updates.update(state="pending", due_at=now + timedelta(minutes=RETRY_DELAYS[attempts - 1]))
    else:
        updates.update(state="settled", settled_at=now, purge_at=now + DAY)
        unset["fallback_key"] = ""
        unset["resume_key"] = ""
    jobs.update_one(owned_job(job), {"$set": updates, "$unset": unset})


def requeue_job(job: dict, due_at: datetime) -> None:
    jobs.update_one(
        owned_job(job),
        {"$set": {"state": "pending", "due_at": due_at}, "$unset": {"owner": "", "claim_until": ""}},
    )


def completed_trackers(key: str, now: datetime) -> set[str]:
    completed = (episode_syncs.find_one({"_id": key, "purge_at": {"$gt": now}}) or {}).get("trackers", {})
    return {tracker for tracker, at in completed.items() if at > now - WATCH_WINDOW}


def mark_tracker_done(key: str, uid: str, tracker: str) -> None:
    now = utc_now()
    episode_syncs.update_one(
        {"_id": key},
        {"$set": {"uid": uid, f"trackers.{tracker}": now}, "$max": {"purge_at": now + WATCH_WINDOW}},
        upsert=True,
    )

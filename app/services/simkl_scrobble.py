import asyncio

from app.api import simkl as simkl_api
from app.lib.log import get_logger
from app.services.simkl_auth import call_with_simkl_token
from app.services.simkl_membership import (
    SimklMembershipBusyError,
    SimklMembershipRateLimitError,
    get_simkl_membership,
)
from app.services.simkl_service import is_completed_on_list, matches_membership, rewatch_completed_enabled
from app.services.simkl_writes import SimklWriteBusyError, SimklWritePausedError, simkl_write_lease
from app.services.sync_result import TrackerResult

_logger = get_logger("sync")


async def sync_scrobble(user, ids, played, action, before_write) -> TrackerResult:
    token = user.get("simkl_access_token")
    if not token:
        return TrackerResult("skipped", "not connected")
    if not user.get("simkl_enabled", True) or not user.get("simkl_sync_progress", True):
        return TrackerResult("skipped", "sync off")
    if user.get("simkl_token_expired"):
        return TrackerResult("skipped", "token expired")
    from app.services.db.tokens import simkl_pause_until

    if simkl_pause_until(str(user["uid"])) is not None:
        _logger.debug("Skipping Simkl scrobble: user is in Simkl 429 pause")
        return TrackerResult("skipped", "rate limited")
    if played["content_type"] == "movie" or not played["duration"]:
        return TrackerResult("skipped", "invalid playback")
    media_ids = {
        key: value
        for key, value in {"simkl": ids.simkl_id, "mal": ids.mal_id, "anilist": ids.anilist_id, "kitsu": ids.kitsu_id}.items()
        if value
    }
    if not media_ids.keys() - {"kitsu"}:  # Simkl's own match for a Kitsu ID can be another show.
        return TrackerResult("skipped", "no ID mapping")
    if "simkl" in media_ids:
        media_ids["simkl"] = int(media_ids["simkl"])

    payload = {
        "progress": min(100, round(100 * played["current_time"] / played["duration"], 2)),
        "anime": {"ids": media_ids},
        "episode": {"number": played["parsed"]["episode"]},
    }
    if payload["progress"] >= played["threshold"] > 100 * played["current_time"] / played["duration"]:
        payload["progress"] = played["threshold"] - 0.01

    # The list check runs before the write lease and token call: it may refresh the token, and the
    # write must then use the refreshed one (as in simkl_service).
    leave_completed = not rewatch_completed_enabled(user)
    if not user.get("sync_unlisted", True) or leave_completed:
        try:
            membership = await get_simkl_membership(user["uid"], token)
        except SimklMembershipRateLimitError:
            return TrackerResult("skipped", "rate limited")
        except SimklMembershipBusyError:
            return TrackerResult("skipped", "busy")
        except Exception as error:
            _logger.warning("Simkl scrobble list check failed: %s", type(error).__name__)
            return TrackerResult("fail", type(error).__name__)
        if leave_completed and is_completed_on_list(membership, media_ids):
            return TrackerResult("skipped", "completed, rewatch off")
        if not user.get("sync_unlisted", True) and not matches_membership(membership, media_ids):
            return TrackerResult("skipped", "not on list and sync_unlisted off")

    async def update(access_token):
        before_write(access_token)
        try:
            return await simkl_api.scrobble(access_token, action, payload, min_progress=played["threshold"])
        except simkl_api.SimklScrobbleLimitedError as error:
            if action != "stop" or not error.collision:
                raise
            await asyncio.sleep(2)
            before_write(access_token)
            return await simkl_api.scrobble(access_token, action, payload, min_progress=played["threshold"])

    try:
        async with simkl_write_lease(user, wait=5 if action == "stop" else 0):
            outcome = await call_with_simkl_token(
                user["uid"], update, count_strikes=action == "stop", token_hint=token
            )
    except (simkl_api.SimklScrobbleLimitedError, SimklWritePausedError):
        return TrackerResult("skipped", "rate limited")
    except SimklWriteBusyError:
        return TrackerResult("skipped", "busy")
    except simkl_api.SimklScopeError:
        return TrackerResult("skipped", "reconnect required")
    except Exception as error:
        _logger.warning("Simkl scrobble failed: %s", type(error).__name__)
        return TrackerResult("fail", type(error).__name__)
    if outcome == "scrobble":
        return TrackerResult("ok")
    return TrackerResult("skipped", "playback saved" if outcome == "pause" else "playback started")

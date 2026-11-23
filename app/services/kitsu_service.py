import asyncio
from datetime import UTC, datetime

from app.api import kitsu as api
from app.lib.log import get_logger
from app.services.db import get_user
from app.services.db.kitsu_grants import (
    claim_kitsu_lease,
    get_kitsu_grant,
    owns_kitsu_lease,
    release_kitsu_lease,
)
from app.services.kitsu_user_auth import KitsuTokenUnavailableError, call_with_kitsu_token
from app.services.sync_result import TrackerResult

logger = get_logger("sync")


class _SyncOwnershipLost(Exception):
    pass


def _progress_changes(entry: dict | None, episode: int, total: int | None, *, allow_rewatch=True) -> dict:
    entry = entry or {}
    previous = entry.get("progress") or 0
    status = entry.get("status")
    rewatching = bool(entry.get("reconsuming"))
    progress = min(episode, total) if total else episode
    starts_rewatch = (
        allow_rewatch and status == "completed" and not rewatching
        and episode == 1 and total != 1 and (total is not None or previous > 1)
    )
    if progress <= previous and not starts_rewatch:
        return {}
    if status == "completed" and not rewatching and not starts_rewatch:
        return {}

    finishing = bool(total and progress >= total)
    now = None
    if not entry.get("startedAt") or (finishing and not entry.get("finishedAt")):
        now = datetime.now(UTC).isoformat(timespec="seconds")
    attrs = {"progress": progress}
    if not entry.get("startedAt"):
        attrs["startedAt"] = now
    if finishing:
        attrs["status"] = "completed"
        if not entry.get("finishedAt"):
            attrs["finishedAt"] = now
        if rewatching:
            attrs["reconsuming"] = False
            attrs["reconsumeCount"] = min(50, (entry.get("reconsumeCount") or 0) + 1)
    else:
        attrs["status"] = "current"
        if starts_rewatch:
            attrs["reconsuming"] = True
    return attrs


async def sync_kitsu_result(
    user: dict, kitsu_id: str, episode: int, sync_unlisted: bool, *, allow_rewatch=True, before_write=None
) -> TrackerResult:
    owner = None
    deadline = asyncio.timeout(25)

    def verify_write_authority() -> None:
        current = get_user(uid)
        current_grant = get_kitsu_grant(current, {"token_expired": 1}) if current else None
        if (
            not current
            or current.get("kitsu_link_id") != link_id
            or not current.get("kitsu_enabled", True)
            or not current.get("kitsu_sync_progress", True)
            or current_grant is None
            or current_grant.get("token_expired")
            or not owns_kitsu_lease(lease_id, owner)
        ):
            raise _SyncOwnershipLost
        if asyncio.get_running_loop().time() >= deadline.when():
            raise TimeoutError("Kitsu sync timed out")

    async def update(token: str) -> TrackerResult:
        entry = await api.get_library_entry(token, user_id, kitsu_id)
        if entry is None and not sync_unlisted:
            return TrackerResult("skipped", "not on list and sync_unlisted off")
        anime = (entry or {}).get("anime") or {}
        total = anime.get("episodeCount")
        if entry is None or not anime:
            total = await api.get_episode_count(kitsu_id)
        total = total if isinstance(total, int) and total > 0 else None
        title = anime.get("canonicalTitle")
        attrs = _progress_changes(entry, episode, total, allow_rewatch=allow_rewatch)
        if not attrs:
            return TrackerResult("skipped", "already up to date", title=title)

        async def write(existing, changes):
            verify_write_authority()
            if before_write:
                before_write(token)
            if existing:
                return await api.update_entry(token, existing["id"], changes)
            return await api.create_entry(token, user_id, kitsu_id, changes)

        try:
            result = await write(entry, attrs)
        except (api.KitsuDuplicateEntryError, TimeoutError) as error:
            latest = await api.get_library_entry(token, user_id, kitsu_id)
            if latest is None and isinstance(error, api.KitsuDuplicateEntryError):
                return TrackerResult("skipped", "hidden entry", title=title)
            if latest is None and entry is not None:
                return TrackerResult("fail", "entry unavailable after write", title=title)
            latest_anime = (latest or {}).get("anime") or {}
            changes = _progress_changes(
                latest, episode, latest_anime.get("episodeCount") or total, allow_rewatch=allow_rewatch
            )
            result = await write(latest, changes) if changes else latest

        if not result or not result.get("status"):
            return TrackerResult("fail", "invalid Kitsu write response", title=title)
        return TrackerResult("ok", title=title)

    try:
        async with deadline:
            if episode < 1:
                return TrackerResult("skipped", "invalid episode")
            grant = get_kitsu_grant(user, {"link_id": 1, "token_expired": 1})
            if (
                not grant
                or grant.get("token_expired")
                or not user.get("kitsu_enabled", True)
                or not user.get("kitsu_sync_progress", True)
            ):
                return TrackerResult("skipped", "Kitsu grant unavailable")
            uid, link_id = str(user["uid"]), grant["link_id"]
            user_id = str(user["kitsu_user_id"])
            lease_id = f"sync:{user_id}:{kitsu_id}"
            owner = claim_kitsu_lease(lease_id)
            if not owner:
                return TrackerResult("skipped", "busy")
            return await call_with_kitsu_token(uid, update, link_id=link_id)
    except _SyncOwnershipLost:
        return TrackerResult("skipped", "link or lease changed")
    except (KitsuTokenUnavailableError, api.KitsuTokenInvalidError):
        return TrackerResult("skipped", "Kitsu grant unavailable")
    except api.KitsuAPIError as error:
        if error.status == 429:
            return TrackerResult("skipped", "Kitsu rate limited")
        return TrackerResult("fail", str(error))
    except TimeoutError:
        return TrackerResult("fail", "Kitsu sync timed out")
    except Exception as error:
        logger.warning("Kitsu sync failed: %s", type(error).__name__)
        return TrackerResult("fail", "Kitsu sync failed")
    finally:
        if owner:
            release_kitsu_lease(lease_id, owner)

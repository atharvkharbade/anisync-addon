"""Push missing AniSync episode marks to the linked Nuvio profile."""

from collections.abc import Callable
from datetime import UTC, datetime

from app.api import nuvio
from app.lib.log import get_logger
from app.services import nuvio_user_auth
from app.services.watched_titles import PushResult, WatchedTitle

logger = get_logger("sync")

PAGE_LIMIT = 100
CHUNK_SIZE = 200
WRITE_LIMIT = 10_000


async def _read_watched(token: str, grant: dict, kinds: dict[str, str]) -> tuple[int, set, set[str]] | None:
    profiles = await nuvio.profiles(token, grant["account_id"])
    profile = nuvio_user_auth.linked_profile(profiles, grant)
    cursor = await nuvio.watched_cursor(token, profile.index)
    watched = set()
    unsafe: set[str] = set()
    row_ids = set()
    for page in range(1, PAGE_LIMIT + 1):
        rows = await nuvio.watched_page(token, profile.index, page)
        if len(rows) > nuvio.PAGE_SIZE:
            return None
        for row in rows:
            if row.get("user_id", grant["account_id"]) != grant["account_id"]:
                return None
            if row.get("profile_id", profile.index) != profile.index:
                return None
            row_id = row.get("id")
            if isinstance(row_id, str):
                if row_id in row_ids:
                    return None
                row_ids.add(row_id)
            content_id = row.get("content_id")
            if not isinstance(content_id, str) or content_id not in kinds or content_id in unsafe:
                continue
            kind = kinds[content_id]
            season, episode = row.get("season"), row.get("episode")
            if kind == "movie" and row.get("content_type") == "movie" and season is None and episode is None:
                watched.add((content_id, 1))
            elif (
                kind == "series" and row.get("content_type") in ("series", "anime")
                and type(season) is int and type(episode) is int and season > 0 and episode > 0
            ):
                if season == 1:
                    watched.add((content_id, episode))
            elif (
                kind == "series" and row.get("content_type") in ("series", "anime")
                and season is None and episode is None
            ):
                # Nuvio's own "whole show watched" mark, saved next to the episode rows when a show
                # is marked complete. The episode rows still say what's missing, so nothing to do.
                continue
            else:
                unsafe.add(content_id)
                logger.debug("Skipping Nuvio watched sync for %s: unexpected row shape", content_id)
        if len(rows) < nuvio.PAGE_SIZE:
            if await nuvio.watched_cursor(token, profile.index) == cursor:
                if unsafe:
                    watched = {pair for pair in watched if pair[0] not in unsafe}
                return profile.index, watched, unsafe
            return None
    return None


async def push(
    grant: dict,
    pending: list[tuple[WatchedTitle, int]],
    *,
    before_write: Callable[[], None],
    checkpoint: Callable[[dict[str, int | str]], None],
    result: PushResult,
) -> None:
    if not pending:
        return
    kinds = {title.content_id: title.kind for title, _ in pending}
    snapshot = await nuvio_user_auth.with_access(grant, lambda token: _read_watched(token, grant, kinds))
    if snapshot is None:
        result.partial = result.retry = True
        return
    profile_index, watched, unsafe = snapshot
    changes = []
    confirmed = {}
    updated_titles: set[str] = set()
    staged_ranges: dict[str, tuple[WatchedTitle, int, int]] = {}
    cumulative_ranges: dict[str, tuple[WatchedTitle, int, int]] = {}
    synced_titles: list[WatchedTitle] = []
    pushed_ids: set[str] = set()

    def _range_label(title: WatchedTitle, lo: int, hi: int) -> str:
        if title.kind == "movie":
            return "Movie"
        return f"Ep {lo}-{hi}" if lo < hi else f"Ep {lo}"

    async def send(token: str) -> None:
        before_write()
        await nuvio.push_watched(token, profile_index, changes)

    async def flush() -> bool:
        if changes:
            try:
                await nuvio_user_auth.with_access(grant, send)
            except nuvio.RequestTimeout:
                result.partial = result.retry = True
                return False
            result.written += len(changes)
            updated_titles.update(row["content_id"] for row in changes)
            result.titles_updated = len(updated_titles)
            for kid, (t, lo, hi) in staged_ranges.items():
                prev = cumulative_ranges.get(kid)
                merged_lo = min(prev[1], lo) if prev else lo
                merged_hi = max(prev[2], hi) if prev else hi
                cumulative_ranges[kid] = (t, merged_lo, merged_hi)
                result.record_updated(t, _range_label(t, merged_lo, merged_hi))
            staged_ranges.clear()
            changes.clear()
        if confirmed:
            checkpoint(confirmed.copy())
            confirmed.clear()
        for t in synced_titles:
            result.record_synced(t)
        synced_titles.clear()
        return True

    now = datetime.now(UTC)
    for idx, (title, start) in enumerate(pending):
        if title.content_id in unsafe:
            result.record_skipped(title, "Skipped: unexpected Nuvio watch data")
            continue
        for episode in range(start + 1, title.progress + 1):
            if (title.content_id, episode) not in watched:
                if result.written + len(changes) >= WRITE_LIMIT:
                    result.partial = result.retry = True
                    await flush()
                    for rem_idx in range(idx, len(pending)):
                        rem_title = pending[rem_idx][0]
                        if rem_title.kitsu_id not in cumulative_ranges:
                            result.record_checked(rem_title, "queued", "Queued for next pass")
                    return
                item = {
                    "content_id": title.content_id, "content_type": title.kind,
                    "title": title.title, "watched_at": int((title.updated_at or now).timestamp() * 1000),
                }
                if title.kind == "series":
                    item.update(season=1, episode=episode)
                changes.append(item)
                pushed_ids.add(title.kitsu_id)
                prev = staged_ranges.get(title.kitsu_id)
                staged_ranges[title.kitsu_id] = (
                    title,
                    min(prev[1], episode) if prev else episode,
                    max(prev[2], episode) if prev else episode,
                )
            confirmed[title.kitsu_id] = title.confirmed(episode)
            if (len(changes) == CHUNK_SIZE or len(confirmed) == CHUNK_SIZE) and not await flush():
                return
        if title.kitsu_id not in pushed_ids:
            synced_titles.append(title)
    await flush()

"""Push missing AniSync episode marks to the linked Nuvio profile."""

import asyncio
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from functools import cache, partial
from itertools import count

from app.api import nuvio
from app.lib.log import get_logger
from app.services import nuvio_user_auth
from app.services.watched_titles import PushResult, WatchedTitle

logger = get_logger("sync")

# Rows of every addon count, not only AniSync's. A saved copy of this many rows is about 12 MB, under
# MongoDB's 16 MB document limit.
MAX_HISTORY_ROWS = 200_000
RETRY_PAUSE = 1
WAIT_BEAT = 15
CHUNK_SIZE = 200
WRITE_LIMIT = 10_000


# Only AniSync's own items matter here; the saved copy keeps nothing else.
_OWN_PREFIX = "kitsu:"
DELTA_PAGE_LIMIT = 20
RowKey = tuple[str, int | None, int | None]
# Runs one request with a valid access token, so an expired one repeats that request and not the whole read.
Call = Callable[[Callable[[str], Awaitable]], Awaitable]
# A long history takes minutes and tens of MB; more than this many at once per worker wait their turn.
_full_reads = asyncio.Semaphore(2)


@cache
def _snapshot_indexes(collection) -> None:
    # Accounts that stop syncing drop out after a month; the next run then reads everything again.
    collection.create_index("updated_at", expireAfterSeconds=30 * 24 * 3600)
    collection.create_index([("uid", 1), ("account_id", 1)])


def _snapshots():
    from app.services.db.connection import db

    collection = db.get_collection("nuvio_watched_snapshots")
    try:
        _snapshot_indexes(collection)
    except Exception as error:
        logger.debug("Nuvio watched snapshot indexes not created: %s", type(error).__name__)
    return collection


def _snapshot_key(grant: dict, profile_index: int) -> str:
    return f"{grant['_id']}:{grant['account_id']}:{profile_index}"


def _load_snapshot(grant: dict, profile_index: int) -> dict | None:
    try:
        return _snapshots().find_one({"_id": _snapshot_key(grant, profile_index)})
    except Exception as error:
        logger.debug("Nuvio watched snapshot unreadable: %s", type(error).__name__)
        return None


def _save_snapshot(grant: dict, profile_index: int, cursor: int, rows: dict[RowKey, str], resync: str | None = None) -> None:
    try:
        _snapshots().replace_one(
            {"_id": _snapshot_key(grant, profile_index)},
            {
                "_id": _snapshot_key(grant, profile_index), "uid": grant["_id"], "account_id": grant["account_id"],
                "profile": profile_index, "cursor": cursor, "updated_at": datetime.now(UTC),
                "resync": resync,
                "rows": [[cid, season, episode, kind] for (cid, season, episode), kind in rows.items()],
            },
            upsert=True,
        )
    except Exception as error:
        # An older copy stays valid: its cursor still says which changes to read.
        logger.warning("Nuvio watched snapshot not saved: %s", type(error).__name__)


def _row_key(row: dict) -> RowKey | None:
    content_id = row.get("content_id")
    if not isinstance(content_id, str) or not content_id.startswith(_OWN_PREFIX):
        return None
    return content_id, row.get("season"), row.get("episode")


def _classify(rows: dict[RowKey, str], kinds: dict[str, str]) -> tuple[set, set[str], set[str]]:
    watched = set()
    unsafe: set[str] = set()
    whole_show: set[str] = set()
    for (content_id, season, episode), content_type in rows.items():
        if content_id not in kinds or content_id in unsafe:
            continue
        kind = kinds[content_id]
        if kind == "movie" and content_type == "movie" and season is None and episode is None:
            watched.add((content_id, 1))
        elif (
            kind == "series" and content_type in ("series", "anime")
            and (
                (type(season) is int and type(episode) is int and season > 0 and episode > 0)
                or (type(season) is int and season == 0 and type(episode) is int and episode >= 0)
            )
        ):
            if season == 1:
                watched.add((content_id, episode))
        elif kind == "series" and content_type in ("series", "anime") and season is None and episode is None:
            whole_show.add(content_id)
        else:
            unsafe.add(content_id)
            logger.debug("Skipping Nuvio watched sync for %s: unexpected row shape", content_id)
    if unsafe:
        watched = {pair for pair in watched if pair[0] not in unsafe}
        whole_show -= unsafe
    return watched, unsafe, whole_show


class _OutOfTime(Exception):
    pass


def _check_time(long_read) -> None:
    if long_read and not long_read.tick():
        raise _OutOfTime()


async def _retry_once(call: Call, operation):
    """One slow or failed request must not throw away a read of hundreds of pages."""
    try:
        return await call(operation)
    except nuvio.InvalidSession:
        raise
    except nuvio.NuvioError:
        await asyncio.sleep(RETRY_PAUSE)
        return await call(operation)


async def _read_full(
    call: Call, grant: dict, profile, why: list[str], long_read=None,
) -> tuple[int, dict[RowKey, str]] | None:
    """Every watched row (paged), plus whatever changed while reading."""
    for _ in range(2):
        cursor = await call(lambda token: nuvio.watched_cursor(token, profile.index))
        read = await _read_pages(call, grant, profile, why, long_read)
        if read is None:
            return None
        rows, newest = read
        _check_time(long_read)
        if await call(lambda token: nuvio.watched_cursor(token, profile.index)) == cursor:
            return cursor, rows
        changed = await _apply_changes(call, profile, cursor, rows, newest=newest, long_read=long_read)
        if changed is None:
            break
        cursor, shifted = changed
        # Pages are newest first, so a new row only makes later ones repeat. A row removed or given an
        # older date pulls them forward: one can slip past between two pages without a change of its own.
        if not shifted:
            return cursor, rows
    why.append("nuvio_history_changed")
    return None


async def _read_pages(call: Call, grant: dict, profile, why: list[str], long_read) -> tuple[dict[RowKey, str], int | None] | None:
    """The rows, and the newest watched date when the read began."""
    rows: dict[RowKey, str] = {}
    newest = None
    total = 0
    previous = None
    for page in count(1):
        _check_time(long_read)
        page_rows = await _retry_once(call, lambda token, page=page: nuvio.watched_page(token, profile.index, page))
        if len(page_rows) > nuvio.PAGE_SIZE:
            why.append("nuvio_page_oversize")
            return None
        if page == 1 and page_rows:
            newest = page_rows[0].get("watched_at")
        if page_rows and page_rows == previous:
            why.append("nuvio_duplicate_page")
            return None
        for row in page_rows:
            if row.get("user_id", grant["account_id"]) != grant["account_id"]:
                why.append("nuvio_foreign_account_row")
                return None
            if row.get("profile_id", profile.index) != profile.index:
                why.append("nuvio_foreign_profile_row")
                return None
            key = _row_key(row)
            if key is not None:
                # The newest copy comes first; a repeat further down is older.
                rows.setdefault(key, row.get("content_type"))
        total += len(page_rows)
        if total > MAX_HISTORY_ROWS:
            why.append("nuvio_history_too_long")
            return None
        if len(page_rows) < nuvio.PAGE_SIZE:
            # A lower page cap on Nuvio's side would look like the end of the history.
            if page == 1 and len(page_rows) >= 100 and await _retry_once(
                call, lambda token: nuvio.watched_page(token, profile.index, 2)
            ):
                why.append("nuvio_page_short")
                return None
            return rows, newest
        previous = page_rows


async def _apply_changes(
    call: Call, profile, cursor: int, rows: dict[RowKey, str], *, newest: int | None = None, long_read=None,
) -> tuple[int, bool] | None:
    """Apply Nuvio's changes since ``cursor`` to ``rows``.

    Also says whether any row, of any addon, was removed or dated before ``newest``.
    """
    shifted = False
    for _ in range(DELTA_PAGE_LIMIT):
        _check_time(long_read)
        events = await _retry_once(call, lambda token, since=cursor: nuvio.watched_delta(token, profile.index, since))
        for event in events:
            event_id, operation = event.get("event_id"), event.get("operation")
            if type(event_id) is not int or event_id <= cursor or operation not in ("upsert", "delete"):
                return None
            cursor = event_id
            watched_at = event.get("watched_at")
            shifted |= operation == "delete" or (
                type(watched_at) is int and type(newest) is int and watched_at < newest
            )
            key = _row_key(event)
            if key is None:
                continue
            if operation == "upsert":
                rows[key] = event.get("content_type")
            else:
                rows.pop(key, None)
        if len(events) < nuvio.DELTA_LIMIT:
            return cursor, shifted
    return None


async def _read_delta(call: Call, profile, saved: dict) -> tuple[int, dict[RowKey, str]] | None:
    """The saved rows plus Nuvio's changes since the saved cursor; None means read everything instead."""
    cursor = saved.get("cursor")
    if saved.get("profile") != profile.index or type(cursor) is not int or cursor < 0:
        return None
    rows: dict[RowKey, str] = {}
    for item in saved.get("rows") or []:
        if not (isinstance(item, list) and len(item) == 4 and isinstance(item[0], str)):
            return None
        rows[(item[0], item[1], item[2])] = item[3]
    changed = await _apply_changes(call, profile, cursor, rows)
    return (changed[0], rows) if changed else None


async def _wait_for_turn(long_read) -> None:
    """Hold one of this worker's full-read places; waiting for it doesn't use up the reading time."""
    if long_read is None:
        await _full_reads.acquire()
        return
    while True:
        long_read.restart()
        try:
            await asyncio.wait_for(_full_reads.acquire(), WAIT_BEAT)
            return
        except TimeoutError:
            continue


async def _read_watched(
    call: Call, grant: dict, kinds: dict[str, str], why: list[str] | None = None, *,
    resync: str | None = None, allow_full: bool = True, long_read=None,
) -> tuple[int, set, set[str], set[str]] | None:
    """``resync`` names a requested re-sync: its first pass reads everything, later ones only the changes."""
    why = why if why is not None else []
    profiles = await call(lambda token: nuvio.profiles(token, grant["account_id"]))
    profile = nuvio_user_auth.linked_profile(profiles, grant)
    read = None
    saved = _load_snapshot(grant, profile.index)
    if saved and resync and saved.get("resync") != resync:
        saved = None
    if saved:
        try:
            read = await _read_delta(call, profile, saved)
        except (nuvio.InvalidSession, nuvio.RequestTimeout):
            raise
        except nuvio.NuvioError:
            read = None
    if read is None:
        if not allow_full:
            why.append("nuvio_history_waiting")
            return None
        await _wait_for_turn(long_read)
        try:
            if long_read:
                long_read.restart()
            read = await _read_full(call, grant, profile, why, long_read)
        except _OutOfTime:
            why.append("nuvio_read_timeout")
            return None
        finally:
            _full_reads.release()
        if read is None:
            return None
        if long_read:
            long_read.done()
    cursor, rows = read
    _save_snapshot(grant, profile.index, cursor, rows, resync or (saved or {}).get("resync"))
    return (profile.index, *_classify(rows, kinds))


async def push(
    grant: dict,
    pending: list[tuple[WatchedTitle, int]],
    *,
    before_write: Callable[[], None],
    checkpoint: Callable[[dict[str, int | str]], None],
    result: PushResult,
    completed_marked: set[str] | None = None,
    mark_completed: Callable[[set[str]], None] | None = None,
    resync: str | None = None,
    allow_full: bool = True,
    long_read=None,
) -> None:
    if not pending:
        return
    kinds = {title.content_id: title.kind for title, _ in pending}
    why: list[str] = []
    snapshot = await _read_watched(
        partial(nuvio_user_auth.with_access, grant), grant, kinds, why,
        resync=resync, allow_full=allow_full, long_read=long_read,
    )
    if snapshot is None:
        result.partial = result.retry = True
        result.reasons.update(why or ["nuvio_history_unreadable"])
        return
    result.history_read = True
    profile_index, watched, unsafe, whole_show = snapshot
    already_marked = completed_marked or set()
    changes = []
    confirmed = {}
    staged_marked: set[str] = set()
    updated_titles: set[str] = set()
    staged_ranges: dict[str, tuple[WatchedTitle, int, int]] = {}
    staged_completed: dict[str, WatchedTitle] = {}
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
                result.reasons.add("nuvio_write_timeout")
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
            for kid, t in staged_completed.items():
                result.record_updated(t, "Marked completed")
            staged_ranges.clear()
            staged_completed.clear()
            changes.clear()
        if confirmed:
            checkpoint(confirmed.copy())
            confirmed.clear()
        if staged_marked:
            if mark_completed:
                mark_completed(staged_marked.copy())
            staged_marked.clear()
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
                    result.reasons.add("nuvio_write_limit")
                    await flush()
                    for rem_idx in range(idx, len(pending)):
                        rem_title = pending[rem_idx][0]
                        if rem_title.kitsu_id not in cumulative_ranges and rem_title.kitsu_id not in pushed_ids:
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
        if title.needs_completed_mark and title.kitsu_id not in already_marked:
            if title.content_id not in whole_show:
                if result.written + len(changes) >= WRITE_LIMIT:
                    result.partial = result.retry = True
                    result.reasons.add("nuvio_write_limit")
                    await flush()
                    for rem_idx in range(idx, len(pending)):
                        rem_title = pending[rem_idx][0]
                        if rem_title.kitsu_id not in cumulative_ranges and rem_title.kitsu_id not in pushed_ids:
                            result.record_checked(rem_title, "queued", "Queued for next pass")
                    return
                changes.append({
                    "content_id": title.content_id,
                    "content_type": "series",
                    "title": title.title,
                    "season": None,
                    "episode": None,
                    "watched_at": int((title.updated_at or now).timestamp() * 1000),
                })
                pushed_ids.add(title.kitsu_id)
                staged_completed[title.kitsu_id] = title
            staged_marked.add(title.kitsu_id)
            if len(changes) == CHUNK_SIZE and not await flush():
                return
        if title.kitsu_id not in pushed_ids:
            synced_titles.append(title)
    await flush()

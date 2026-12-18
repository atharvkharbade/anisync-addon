"""Push missing AniSync episode marks to the linked Nuvio profile."""

from collections.abc import Callable
from functools import cache
from datetime import UTC, datetime

from app.api import nuvio
from app.lib.log import get_logger
from app.services import nuvio_user_auth
from app.services.watched_titles import PushResult, WatchedTitle

logger = get_logger("sync")

PAGE_LIMIT = 100
CHUNK_SIZE = 200
WRITE_LIMIT = 10_000


# Only AniSync's own items matter here; the saved copy keeps nothing else.
_OWN_PREFIX = "kitsu:"
DELTA_PAGE_LIMIT = 20
RowKey = tuple[str, int | None, int | None]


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


def _save_snapshot(grant: dict, profile_index: int, cursor: int, rows: dict[RowKey, str]) -> None:
    try:
        _snapshots().replace_one(
            {"_id": _snapshot_key(grant, profile_index)},
            {
                "_id": _snapshot_key(grant, profile_index), "uid": grant["_id"], "account_id": grant["account_id"],
                "profile": profile_index, "cursor": cursor, "updated_at": datetime.now(UTC),
                "rows": [[cid, season, episode, kind] for (cid, season, episode), kind in rows.items()],
            },
            upsert=True,
        )
    except Exception as error:
        logger.debug("Nuvio watched snapshot not saved: %s", type(error).__name__)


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


async def _read_full(token: str, grant: dict, profile, why: list[str]) -> tuple[int, dict[RowKey, str]] | None:
    """Every watched row (paged). The cursor must not move while reading, or the read is retried later."""
    cursor = await nuvio.watched_cursor(token, profile.index)
    rows: dict[RowKey, str] = {}
    row_ids = set()
    for page in range(1, PAGE_LIMIT + 1):
        page_rows = await nuvio.watched_page(token, profile.index, page)
        if len(page_rows) > nuvio.PAGE_SIZE:
            why.append("nuvio_page_oversize")
            return None
        for row in page_rows:
            if row.get("user_id", grant["account_id"]) != grant["account_id"]:
                why.append("nuvio_foreign_account_row")
                return None
            if row.get("profile_id", profile.index) != profile.index:
                why.append("nuvio_foreign_profile_row")
                return None
            row_id = row.get("id")
            if isinstance(row_id, str):
                if row_id in row_ids:
                    why.append("nuvio_duplicate_row")
                    return None
                row_ids.add(row_id)
            key = _row_key(row)
            if key is not None:
                rows[key] = row.get("content_type")
        if len(page_rows) < nuvio.PAGE_SIZE:
            if await nuvio.watched_cursor(token, profile.index) == cursor:
                return cursor, rows
            why.append("nuvio_history_changed")
            return None
    why.append("nuvio_history_too_long")
    return None


async def _read_delta(token: str, profile, saved: dict) -> tuple[int, dict[RowKey, str]] | None:
    """The saved rows plus Nuvio's changes since the saved cursor; None means read everything instead."""
    cursor = saved.get("cursor")
    if saved.get("profile") != profile.index or type(cursor) is not int or cursor < 0:
        return None
    rows: dict[RowKey, str] = {}
    for item in saved.get("rows") or []:
        if not (isinstance(item, list) and len(item) == 4 and isinstance(item[0], str)):
            return None
        rows[(item[0], item[1], item[2])] = item[3]
    for _ in range(DELTA_PAGE_LIMIT):
        events = await nuvio.watched_delta(token, profile.index, cursor)
        for event in events:
            event_id, operation = event.get("event_id"), event.get("operation")
            if type(event_id) is not int or event_id <= cursor or operation not in ("upsert", "delete"):
                return None
            cursor = event_id
            key = _row_key(event)
            if key is None:
                continue
            if operation == "upsert":
                rows[key] = event.get("content_type")
            else:
                rows.pop(key, None)
        if len(events) < nuvio.DELTA_LIMIT:
            return cursor, rows
    return None


async def _read_watched(
    token: str, grant: dict, kinds: dict[str, str], why: list[str] | None = None, *, full_read: bool = False,
) -> tuple[int, set, set[str], set[str]] | None:
    why = why if why is not None else []
    profiles = await nuvio.profiles(token, grant["account_id"])
    profile = nuvio_user_auth.linked_profile(profiles, grant)
    read = None
    saved = None if full_read else _load_snapshot(grant, profile.index)
    if saved:
        try:
            read = await _read_delta(token, profile, saved)
        except nuvio.NuvioError:
            read = None
    if read is None:
        read = await _read_full(token, grant, profile, why)
        if read is None:
            return None
    cursor, rows = read
    _save_snapshot(grant, profile.index, cursor, rows)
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
    full_read: bool = False,
) -> None:
    if not pending:
        return
    kinds = {title.content_id: title.kind for title, _ in pending}
    why: list[str] = []
    snapshot = await nuvio_user_auth.with_access(
        grant, lambda token: _read_watched(token, grant, kinds, why, full_read=full_read),
    )
    if snapshot is None:
        result.partial = result.retry = True
        result.reasons.update(why or ["nuvio_history_unreadable"])
        return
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

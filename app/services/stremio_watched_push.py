"""Merge tracker marks into freshly read Stremio library items."""

from collections import Counter
from collections.abc import Callable
from datetime import UTC, datetime

from app.api import stremio
from app.lib.watched_bitfield import InvalidWatchedField, add_watched
from app.services.episode_skip import SkipOptions
from app.services.watched_titles import PushResult, WatchedTitle

CHUNK_SIZE = 25
CREATE_LIMIT = 500


def _by_id(items: list[dict]) -> dict[str, dict]:
    indexed = {}
    for item in items:
        key = item.get("_id")
        if not isinstance(key, str) or not key or key in indexed:
            raise stremio.StremioError()
        indexed[key] = item
    return indexed


async def _read_all(key: str) -> dict[str, dict] | None:
    meta = await stremio.datastore_meta_library(key)
    items = _by_id(await stremio.datastore_get_library(key))
    if items.keys() - meta.keys():
        return None
    missing = sorted(meta.keys() - items.keys())
    for start in range(0, len(missing), CHUNK_SIZE):
        ids = missing[start:start + CHUNK_SIZE]
        received = _by_id(await stremio.datastore_get_library(key, ids=ids))
        if received.keys() != set(ids):
            return None
        items.update(received)
    return items


def _timestamp(value: datetime) -> str:
    return value.isoformat(timespec="milliseconds").replace("+00:00", "Z")


def _new_item(title: WatchedTitle, now: datetime) -> dict:
    return {
        "_id": title.content_id, "name": title.title, "type": title.kind, "poster": title.poster,
        "posterShape": "poster", "removed": True, "temp": True, "_ctime": _timestamp(now),
        "_mtime": _timestamp(now),
        "state": {
            "lastWatched": _timestamp(title.updated_at or now),
            "timeWatched": 0, "timeOffset": 0, "overallTimeWatched": 0,
            "timesWatched": 0, "flaggedWatched": 0, "duration": 0, "video_id": None,
            "watched": None, "noNotif": False,
        },
        "behaviorHints": {"defaultVideoId": None, "featuredVideoId": None, "hasScheduledVideos": False},
    }


def _change(item: dict, title: WatchedTitle, start: int) -> dict | None:
    state = item.get("state")
    if not isinstance(state, dict) or item.get("type") != title.kind:
        raise InvalidWatchedField()
    if title.kind == "movie":
        watched = state.get("timesWatched")
        if type(watched) is not int or watched < 0:
            raise InvalidWatchedField()
        # AniSync's movie meta lists the film as one video with the meta id; Stremio's checkmark reads that bit.
        value = add_watched(state.get("watched"), [title.content_id], 0, 1)
        if watched and value is None:
            return None
        return {**state, "timesWatched": max(watched, 1), **({"watched": value} if value is not None else {})}
    videos = [f"{title.content_id}:{episode}" for episode in range(1, title.total + 1)]
    value = add_watched(state.get("watched"), videos, start, title.progress)
    current_video = state.get("video_id")
    if value is not None and current_video not in (None, "") and current_video not in videos:
        raise InvalidWatchedField()
    return {**state, "watched": value} if value is not None else None


def _older_than_now(item: dict, now: datetime) -> bool:
    value = item.get("_mtime")
    if isinstance(value, str):
        try:
            modified = datetime.fromisoformat(value)
        except ValueError:
            pass
        else:
            if modified.tzinfo is not None:
                return modified.replace(microsecond=0) < now.replace(microsecond=0)
    raise InvalidWatchedField()


def _foreign(result: PushResult) -> None:
    result.partial = True
    result.skipped_foreign += 1


async def push(
    grant: dict,
    pending: list[tuple[WatchedTitle, int]],
    *,
    before_write: Callable[[], None],
    checkpoint: Callable[[dict[str, int | str]], None],
    result: PushResult,
    options: SkipOptions | None = None,
) -> None:
    if options and options.any:
        eligible = []
        for title, start in pending:
            if title.kind == "series":
                result.skipped_hidden_episodes.add(title.kitsu_id)
                result.partial = True
            else:
                eligible.append((title, start))
        pending = eligible
    if not pending:
        return
    key = grant["auth_key"]
    library = await _read_all(key)
    if library is None:
        result.partial = result.retry = True
        return
    planned = []
    owners = Counter(alias for title, _ in pending for alias in (title.content_id, *title.aliases))
    for title, start in pending:
        ids = (title.content_id, *title.aliases)
        known = library.keys() & set(ids)
        if len(known) > 1 or any(owners[alias] > 1 for alias in ids):
            _foreign(result)
        else:
            planned.append((title, start, next(iter(known), None), ids))

    created = 0
    for offset in range(0, len(planned), CHUNK_SIZE):
        chunk = planned[offset:offset + CHUNK_SIZE]
        new_ids = {alias for _, _, existing, ids in chunk if existing is None for alias in ids}
        metadata = await stremio.datastore_meta_library(key) if new_ids else {}
        target_ids = new_ids | {existing for _, _, existing, _ in chunk if existing is not None}
        current = _by_id(await stremio.datastore_get_library(key, ids=sorted(target_ids)))
        if current.keys() - target_ids:
            result.partial = result.retry = True
            return

        now = datetime.now(UTC)
        changes = []
        confirmed = {}
        for title, start, existing, aliases in chunk:
            known = current.keys() & set(aliases)
            if len(known) > 1:
                _foreign(result)
                continue
            if existing is None and ((metadata.keys() & set(aliases)) - known):
                result.partial = result.retry = True
                continue
            target = existing or next(iter(known), None)
            if target and target not in current:
                result.partial = result.retry = True
                continue
            if target is None and created >= CREATE_LIMIT:
                result.partial = result.retry = True
                continue
            item = current[target] if target else _new_item(title, now)
            try:
                state = _change(item, title, start)
                if state is not None:
                    if target and not _older_than_now(item, now):
                        result.partial = result.retry = True
                        continue
                    changes.append({**item, "state": state, "_mtime": _timestamp(now)})
                    created += int(target is None)
            except InvalidWatchedField:
                _foreign(result)
                continue
            confirmed[title.kitsu_id] = title.confirmed(title.progress)
        if changes:
            before_write()
            await stremio.datastore_put_library(key, changes)
            result.written += len(changes)
        if confirmed:
            checkpoint(confirmed)

"""Merge tracker marks into freshly read Stremio library items."""

from collections import Counter
from collections.abc import Callable
from datetime import UTC, datetime

from app.api import stremio
from app.lib.watched_bitfield import InvalidWatchedField, add_watched, parse
from app.services.episode_skip import SkipOptions
from app.services.stremio_credentials import stremio_key
from app.services.watched_titles import PushResult, WatchedTitle

CHUNK_SIZE = 25
CREATE_LIMIT = 500
LISTED_TWICE = "Listed twice in Stremio library"


def _by_id(items: list[dict]) -> tuple[dict[str, dict], set[str]]:
    """Index entries by id, and name the ids Stremio lists more than once.

    Which copy a save would change is unknown, so a repeated id must never be written to.
    """
    indexed: dict[str, dict] = {}
    repeated = set()
    for item in items:
        key = item.get("_id")
        if not isinstance(key, str) or not key:
            raise stremio.StremioError("library_id_shape")
        if key in indexed:
            repeated.add(key)
        indexed[key] = item
    return indexed, repeated


async def _read_all(key: str) -> tuple[dict[str, dict], set[str]] | None:
    meta, listed_twice = await stremio.datastore_meta_library(key)
    items, repeated = _by_id(await stremio.datastore_get_library(key))
    if items.keys() - meta.keys():
        return None
    missing = sorted(meta.keys() - items.keys())
    for start in range(0, len(missing), CHUNK_SIZE):
        ids = missing[start:start + CHUNK_SIZE]
        received, received_twice = _by_id(await stremio.datastore_get_library(key, ids=ids))
        if received.keys() != set(ids):
            return None
        items.update(received)
        repeated |= received_twice
    return items, repeated | listed_twice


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


def _preferred_copy(title: WatchedTitle, copies: dict[str, dict]) -> str | None:
    """Pick the one library entry to update when a show is saved under several of its ids."""
    active = [alias for alias, item in copies.items() if not item.get("removed")]
    if len(active) == 1:
        return active[0]
    if not active and title.content_id in copies:
        return title.content_id
    return None


def _reanchored(value, title: WatchedTitle, videos: list[str]):
    """Read two harmless legacy shapes of Stremio's watched field that name no current video.

    An all-clear field (e.g. Stremio's own ``undefined:1:…``) holds nothing to keep, so it is
    treated as empty. A one-video field anchored on the bare show id comes from a special that
    was once played as a single video; that video is this show's first episode.
    """
    if not isinstance(value, str) or not value or not videos:
        return value
    field = parse(value, len(videos))
    if field.anchor in videos:
        return value
    if not any(field.values):
        return None
    if field.anchor == title.content_id and field.length == 1:
        return f"{videos[0]}:1:{value.rsplit(':', 1)[1]}"
    return value


def _stale(value, videos: list[str]):
    """A field whose every watched bit lands outside the show's episodes (Stremio wrote it for a different
    video list) marks nothing real, so it is treated as empty. A field that is only partly off is still refused."""
    if not isinstance(value, str) or not value or not videos:
        return value
    field = parse(value, len(videos))
    if field.anchor not in videos:
        return value
    offset = field.length - videos.index(field.anchor) - 1
    bits = [index for index in range(len(field.values) * 8) if field.values[index // 8] & (1 << (index % 8))]
    if bits and all(not 0 <= index - offset < len(videos) for index in bits):
        return None
    return value


def _change(
    item: dict,
    title: WatchedTitle,
    start: int,
    *,
    mark_completed: bool = False,
    now: datetime | None = None,
) -> dict | None:
    state = item.get("state")
    if not isinstance(state, dict) or item.get("type") != title.kind:
        raise InvalidWatchedField()
    if title.kind == "movie":
        watched = state.get("timesWatched")
        if type(watched) is not int or watched < 0:
            raise InvalidWatchedField()
        # AniSync's movie meta lists the film as one video with the meta id; Stremio's checkmark reads that bit.
        value = add_watched(_reanchored(state.get("watched"), title, [title.content_id]), [title.content_id], 0, 1)
        if watched and value is None:
            return None
        return {**state, "timesWatched": max(watched, 1), **({"watched": value} if value is not None else {})}
    videos = [f"{title.content_id}:{episode}" for episode in range(1, title.total + 1)]
    value = (
        add_watched(_stale(_reanchored(state.get("watched"), title, videos), videos), videos, start, title.progress)
        if start < title.progress
        else None
    )
    current_video = state.get("video_id")
    # A special once played as a single video keeps the bare show id as its last video; that is this show.
    if (
        value is not None and current_video not in (None, "", title.content_id)
        and current_video not in videos
    ):
        raise InvalidWatchedField()
    times_watched = state.get("timesWatched")
    if times_watched is not None and (type(times_watched) is not int or times_watched < 0):
        raise InvalidWatchedField()
    need_completed_mark = mark_completed and title.needs_completed_mark and not (times_watched or 0)
    if value is None and not need_completed_mark:
        return None
    updated = {**state}
    if value is not None:
        updated["watched"] = value
    if need_completed_mark:
        updated["timesWatched"] = max(times_watched or 0, 1)
        updated["lastWatched"] = _timestamp(title.updated_at or now or datetime.now(UTC))
    return updated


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


def _foreign(result: PushResult, title: WatchedTitle, reason: str = "Conflicting library ID") -> None:
    result.partial = True
    result.reasons.add("stremio_foreign")
    result.skipped_foreign += 1
    result.record_skipped(title, reason)


def _progress_label(title: WatchedTitle, start: int, *, completed_only: bool = False) -> str:
    if title.kind == "movie":
        return "Movie"
    if completed_only:
        return "Marked completed"
    first = start + 1
    return f"Ep {first}-{title.progress}" if first < title.progress else f"Ep {title.progress}"


async def push(
    grant: dict,
    pending: list[tuple[WatchedTitle, int]],
    *,
    before_write: Callable[[], None],
    checkpoint: Callable[[dict[str, int | str]], None],
    result: PushResult,
    options: SkipOptions | None = None,
    completed_marked: set[str] | None = None,
    mark_completed: Callable[[set[str]], None] | None = None,
) -> None:
    if options and options.any:
        eligible = []
        for title, start in pending:
            if title.kind == "series":
                result.skipped_hidden_episodes.add(title.kitsu_id)
                result.partial = True
                result.reasons.add("episode_filter")
                result.record_skipped(title, "Paused by episode filter")
            else:
                eligible.append((title, start))
        pending = eligible
    if not pending:
        return
    key = stremio_key(grant)
    read = await _read_all(key)
    if read is None:
        result.partial = result.retry = True
        result.reasons.add("stremio_library_unreadable")
        return
    library, repeated = read
    planned = []
    owners = Counter(alias for title, _ in pending for alias in (title.content_id, *title.aliases))
    for title, start in pending:
        ids = (title.content_id, *title.aliases)
        known = library.keys() & set(ids)
        if repeated & set(ids):
            _foreign(result, title, LISTED_TWICE)
        elif any(owners[alias] > 1 for alias in ids):
            _foreign(result, title)
        elif len(known) > 1:
            # The ids are this show's own mapped aliases, so these are copies of one show
            # (e.g. a mal:/anilist: entry left from another catalog). Write to exactly one.
            target = _preferred_copy(title, {alias: library[alias] for alias in known})
            if target is None:
                _foreign(result, title)
            else:
                planned.append((title, start, target, ids))
        else:
            planned.append((title, start, next(iter(known), None), ids))

    created = 0
    for offset in range(0, len(planned), CHUNK_SIZE):
        chunk = planned[offset:offset + CHUNK_SIZE]
        new_ids = {alias for _, _, existing, ids in chunk if existing is None for alias in ids}
        metadata, listed_twice = await stremio.datastore_meta_library(key) if new_ids else ({}, set())
        target_ids = new_ids | {existing for _, _, existing, _ in chunk if existing is not None}
        current, received_twice = _by_id(await stremio.datastore_get_library(key, ids=sorted(target_ids)))
        repeated |= received_twice | listed_twice
        if current.keys() - target_ids:
            result.partial = result.retry = True
            result.reasons.add("stremio_library_changed")
            return

        now = datetime.now(UTC)
        already_marked = completed_marked or set()
        changes = []
        confirmed = {}
        newly_marked: set[str] = set()
        updated_records: list[tuple[WatchedTitle, str]] = []
        synced_records: list[WatchedTitle] = []
        for title, start, existing, aliases in chunk:
            known = current.keys() & set(aliases)
            if repeated & set(aliases):
                _foreign(result, title, LISTED_TWICE)
                continue
            if existing is None and len(known) > 1:
                _foreign(result, title)
                continue
            if existing is None and ((metadata.keys() & set(aliases)) - known):
                result.partial = result.retry = True
                result.reasons.add("stremio_metadata_conflict")
                result.record_checked(title, "queued", "Library metadata conflict (retrying)")
                continue
            target = existing or next(iter(known), None)
            if target and target not in current:
                result.partial = result.retry = True
                result.reasons.add("stremio_item_changed")
                result.record_checked(title, "queued", "Library changed (retrying)")
                continue
            if target is None and created >= CREATE_LIMIT:
                result.partial = result.retry = True
                result.reasons.add("stremio_create_limit")
                result.record_checked(title, "queued", "Queued for next run")
                continue
            item = current[target] if target else _new_item(title, now)
            should_mark = title.needs_completed_mark and title.kitsu_id not in already_marked
            try:
                state = _change(item, title, start, mark_completed=should_mark, now=now)
                if state is not None:
                    if target and not _older_than_now(item, now):
                        result.partial = result.retry = True
                        result.reasons.add("stremio_recently_updated")
                        result.record_checked(title, "queued", "Recently updated in Stremio (retrying)")
                        continue
                    changes.append({**item, "state": state, "_mtime": _timestamp(now)})
                    updated_records.append((title, _progress_label(title, start, completed_only=start >= title.progress)))
                    created += int(target is None)
                else:
                    synced_records.append(title)
            except InvalidWatchedField:
                _foreign(result, title, "Unexpected library format")
                continue
            if start < title.progress:
                confirmed[title.kitsu_id] = title.confirmed(title.progress)
            if should_mark:
                newly_marked.add(title.kitsu_id)
        if changes:
            before_write()
            await stremio.datastore_put_library(key, changes)
            result.written += len(changes)
            result.titles_updated += len(changes)
            for title, detail in updated_records:
                result.record_updated(title, detail)
        if confirmed:
            checkpoint(confirmed)
        if newly_marked and mark_completed:
            mark_completed(newly_marked)
        if confirmed or newly_marked:
            for title in synced_records:
                result.record_synced(title)

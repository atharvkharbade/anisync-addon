"""Project tracker progress onto the episode order served by AniSync metadata."""

import asyncio
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta

from app.lib.anilist_covers import stable_image
from app.services.db import db
from app.services.recommendations.history import ID_FIELDS, _date, _id, _int
from config import kitsu_login_enabled

MAX_EPISODES = 20_000
ITEMS_CAP = 200
# Kitsu metadata fetched per run for titles never opened through AniSync; the rest wait for the next run.
WARM_LIMIT = 150
WARM_CONCURRENCY = 4
SUBTYPES = {"tv", "movie", "ova", "ona", "special", "music"}


@dataclass(frozen=True)
class WatchedTitle:
    kitsu_id: str
    kind: str
    progress: int
    total: int
    title: str
    aliases: tuple[str, ...] = ()
    updated_at: datetime | None = None
    poster: str | None = None
    completed: bool = False

    @property
    def content_id(self) -> str:
        return f"kitsu:{self.kitsu_id}"

    @property
    def needs_completed_mark(self) -> bool:
        return self.kind == "series" and self.completed and self.progress >= self.total > 0

    def confirmed(self, episode: int) -> int | str:
        return "movie" if self.kind == "movie" else episode


@dataclass
class PushResult:
    written: int = 0
    titles_updated: int = 0
    skipped_foreign: int = 0
    skipped_conflicts: int = 0
    titles: int = 0
    partial: bool = False
    retry: bool = False
    # Nuvio's history was actually read; a run with nothing to mark doesn't need it.
    history_read: bool = False
    # Short codes saying why a run was partial, logged so the cause is visible without a debugger.
    reasons: set[str] = field(default_factory=set)
    simkl_paused_until: float | None = None
    skipped_hidden_episodes: set[str] = field(default_factory=set)
    checked_items: list[dict] = field(default_factory=list)
    updated_items: list[dict] = field(default_factory=list)
    skipped_items: list[dict] = field(default_factory=list)
    _checked_idx: dict[str, int] = field(default_factory=dict, repr=False)
    _updated_idx: dict[str, int] = field(default_factory=dict, repr=False)
    _skipped_idx: dict[str, int] = field(default_factory=dict, repr=False)

    @staticmethod
    def _record_entry(bucket: list[dict], index: dict[str, int], entry_id: str, entry_title: str, **fields) -> None:
        entry = {"id": entry_id, "title": str(entry_title or "Unknown Title")[:120], **fields}
        pos = index.get(entry_id)
        if pos is not None:
            bucket[pos] = entry
        elif len(bucket) < ITEMS_CAP:
            index[entry_id] = len(bucket)
            bucket.append(entry)

    @staticmethod
    def _record_in(bucket: list[dict], index: dict[str, int], title: WatchedTitle, **fields) -> None:
        PushResult._record_entry(bucket, index, title.kitsu_id, title.title, **fields)

    def record_checked(self, title: WatchedTitle, status: str, detail: str = "") -> None:
        self._record_in(self.checked_items, self._checked_idx, title, status=status, detail=detail)

    def record_updated(self, title: WatchedTitle, detail: str = "") -> None:
        self._record_in(self.updated_items, self._updated_idx, title, detail=detail)
        self.record_checked(title, "updated", detail)

    def record_skipped(self, title: WatchedTitle, reason: str) -> None:
        self._record_in(self.skipped_items, self._skipped_idx, title, detail=reason)
        self.record_checked(title, "skipped", reason)

    def record_conflict(self, title: str, ids: str = "") -> None:
        self.skipped_conflicts += 1
        detail = f"Trackers disagree on which show this is (IDs: {ids})" if ids else "Trackers disagree on which show this is"
        entry_id = f"conflict:{self.skipped_conflicts}"
        self._record_entry(self.skipped_items, self._skipped_idx, entry_id, title, detail=detail)
        self._record_entry(self.checked_items, self._checked_idx, entry_id, title, status="skipped", detail=detail)

    def record_synced(self, title: WatchedTitle) -> None:
        if title.kitsu_id not in self._checked_idx:
            self.record_checked(title, "synced", "Already synced")

    def carry_writes(self) -> "PushResult":
        """A fresh result for a retry that keeps what this attempt already wrote.

        Per-run counters (skips, totals) reset because the retry counts them again.
        """
        carried = PushResult(written=self.written, titles_updated=self.titles_updated)
        for entry in self.updated_items:
            carried._updated_idx[entry["id"]] = len(carried.updated_items)
            carried.updated_items.append(dict(entry))
            carried._checked_idx[entry["id"]] = len(carried.checked_items)
            carried.checked_items.append({**entry, "status": "updated"})
        return carried

    def items_payload(self) -> dict[str, list[dict]]:
        return {
            "checked": list(self.checked_items),
            "updated": list(self.updated_items),
            "skipped": list(self.skipped_items),
        }


def pending_titles(
    titles: list[WatchedTitle], saved: dict, completed_marked: set[str] | None = None
) -> list[tuple[WatchedTitle, int]]:
    marked = completed_marked or ()
    pending = []
    for title in titles:
        progress = saved.get(title.kitsu_id)
        start = int(progress == "movie") if title.kind == "movie" else progress if type(progress) is int else 0
        if start < title.progress or (title.needs_completed_mark and title.kitsu_id not in marked):
            pending.append((title, max(0, min(start, title.progress))))
    return pending


def _series_total(attrs: dict, included: list, canonical: int | None) -> int:
    numbers = [_int(attrs.get("episodeCount")) or 0]
    numbers.extend(
        _int((row.get("attributes") or {}).get("number")) or 0
        for row in included if isinstance(row, dict) and row.get("type") == "episodes"
    )
    total = max(0, *numbers)
    if total and canonical and canonical > 0:
        return min(total, canonical)
    if not total and canonical and canonical > 0:
        # Kitsu often has no episode count for a show still airing; the trackers' count stands in.
        return canonical
    return total


def _candidates(rows) -> list[dict]:
    return [
        row for row in rows
        if not row.get("playback_only") and _id(row.get("kitsu_id"))
        and ((row.get("progress") or 0) > 0 or row.get("tracker_completed"))
    ]


def _allow_nsfw(user: dict) -> bool:
    return not user.get("hide_nsfw", True) and kitsu_login_enabled()


async def warm_metadata(user: dict, rows, limit: int = WARM_LIMIT) -> int:
    """Fetch missing or purged Kitsu metadata for watched titles. Returns how many are still missing."""
    from app.routes.meta.fetchers import fetch_kitsu_meta

    ids = sorted({_id(row["kitsu_id"]) for row in _candidates(rows)})
    if not ids:
        return 0
    now = datetime.now(UTC)
    fresh = set()
    for doc in db.kitsu_meta_cache.find({"kitsu_id": {"$in": ids}}, {"kitsu_id": 1, "expires_at": 1, "purge_at": 1}):
        expires = _date(doc.get("expires_at"))
        purge = _date(doc.get("purge_at")) or (expires + timedelta(days=30) if expires else None)
        if not purge or purge > now:
            fresh.add(doc["kitsu_id"])
    missing = [kitsu_id for kitsu_id in ids if kitsu_id not in fresh]
    batch, rest = missing[:limit], len(missing) - min(limit, len(missing))
    allow_nsfw = _allow_nsfw(user)
    gate = asyncio.Semaphore(WARM_CONCURRENCY)

    async def warm(kitsu_id: str) -> None:
        async with gate:
            try:
                await fetch_kitsu_meta(kitsu_id, allow_nsfw=allow_nsfw)
            except Exception:
                pass

    await asyncio.gather(*(warm(kitsu_id) for kitsu_id in batch))
    return rest


def project_watched_titles(user: dict, rows) -> tuple[list[WatchedTitle], int]:
    candidates = _candidates(rows)
    if not candidates:
        return [], 0
    now = datetime.now(UTC)
    allow_nsfw = _allow_nsfw(user)
    ids = {_id(row["kitsu_id"]) for row in candidates}
    cache = {
        doc["kitsu_id"]: doc
        for doc in db.kitsu_meta_cache.find(
            {"kitsu_id": {"$in": sorted(ids)}},
            {
                "kitsu_id": 1, "nsfw": 1, "expires_at": 1, "purge_at": 1, "data.data.attributes": 1,
                "data.included.type": 1, "data.included.attributes.number": 1,
            },
        )
    }
    titles = []
    deferred = 0
    for row in candidates:
        kitsu_id = _id(row["kitsu_id"])
        cached = cache.get(kitsu_id, {})
        data = cached.get("data") or {}
        attrs = (data.get("data") or {}).get("attributes") or {}
        tracker_attrs = row.get("kitsu_attributes") or {}
        if not allow_nsfw and (
            row.get("is_adult") or cached.get("nsfw") or attrs.get("nsfw") or tracker_attrs.get("ageRating") == "R18"
        ):
            continue
        expires = _date(cached.get("expires_at"))
        purge = _date(cached.get("purge_at")) or (expires + timedelta(days=30) if expires else None)
        if purge and purge <= now:
            data, attrs = {}, {}
        attrs = {**tracker_attrs, **attrs}
        subtype = str(attrs.get("subtype") or "").lower()
        if subtype not in SUBTYPES:
            deferred += 1
            continue
        kind = "movie" if subtype == "movie" else "series"
        if row.get("expected_kind", kind) != kind:
            deferred += 1
            continue
        canonical = row.get("canonical_episodes")
        total = 1 if kind == "movie" else _series_total(attrs, data.get("included") or [], canonical)
        if not 0 < total <= MAX_EPISODES:
            deferred += 1
            continue
        progress = min(total, canonical or total) if row.get("tracker_completed") else row.get("progress") or 0
        if kind == "movie" and not row.get("tracker_completed"):
            continue
        poster = attrs.get("posterImage") or {}
        title = row.get("title")
        if not title or title == "Unknown Title":
            title = attrs.get("canonicalTitle") or "Unknown Title"
        titles.append(WatchedTitle(
            kitsu_id, kind, min(progress, total), total,
            str(title)[:300],
            tuple(f"{field.removesuffix('_id')}:{value}" for field in ID_FIELDS
                  if field != "kitsu_id" and (value := _id(row.get(field)))),
            _date(row.get("updated_at")) or _date(row.get("completed_at")),
            stable_image(poster, "original", "large", "medium") or None,
            completed=bool(row.get("tracker_completed")) and kind == "series",
        ))
    return sorted(titles, key=lambda title: title.kitsu_id), deferred

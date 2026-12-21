"""One cached copy of each user's Simkl anime list, kept current with Simkl's two-phase sync.

Phase 1 pulls the whole anime list once. After that every refresh reads /sync/activities and
fetches only what moved: list changes with ``date_from``, removals with an ids-only diff, and
rating changes with the ratings delta. Watchlist catalogs, the sync membership check,
recommendations and tracker compare all read this copy, so a normal refresh never downloads the
full library again. See https://api.simkl.org/guides/sync.
"""
import asyncio
from datetime import UTC, datetime, timedelta
from functools import cache
from secrets import token_hex

import httpx
from pymongo.errors import DuplicateKeyError, PyMongoError

from app.api import simkl as simkl_api
from app.lib.log import get_logger
from app.services.db.connection import db
from app.services.simkl_auth import call_with_simkl_token

SIMKL_LIBRARY_COLLECTION = "simkl_library_cache"
_collection = db.get_collection(SIMKL_LIBRARY_COLLECTION)
# Calls within this window share one activities check.
_FRESH_FOR = timedelta(seconds=60)
CATALOG_FRESH_FOR = timedelta(minutes=5)
_CLAIM_FOR = timedelta(seconds=30)
_FORMAT = 1
# Activity buckets that are not list membership or status.
_NOT_LIST_BUCKETS = {"all", "removed_from_list", "rated_at", "playback"}
logger = get_logger("sync")


class SimklLibraryBusyError(Exception):
    pass


class SimklLibraryRateLimitError(Exception):
    pass


@cache
def _ensure_indexes() -> None:
    # Users who stop using Simkl drop out after a month.
    _collection.create_index("checked_at", expireAfterSeconds=30 * 24 * 3600)


def clear_simkl_library(uid: str) -> None:
    """Forget the cached list, e.g. when the Simkl account is connected, changed or removed."""
    try:
        _collection.delete_one({"_id": uid})
    except PyMongoError as error:
        logger.warning("Could not clear Simkl library cache: %s", type(error).__name__)


def _now() -> datetime:
    return datetime.now(UTC).replace(tzinfo=None)


def simkl_id_of(item: dict) -> int | None:
    media = item.get("show") if isinstance(item.get("show"), dict) else item.get("anime")
    value = ((media if isinstance(media, dict) else item).get("ids") or {}).get("simkl")
    return int(value) if str(value).isdigit() else None


def _stored(item: dict) -> dict:
    # Per-episode rows can be huge and nothing here reads them.
    return {key: value for key, value in item.items() if key != "seasons"}


def _merge(items: list, changes: list) -> list:
    """Replace or add each changed entry by Simkl id; date_from only returns changed entries."""
    by_id = {}
    loose = []
    for item in items:
        simkl_id = simkl_id_of(item)
        if simkl_id is None:
            loose.append(item)
        else:
            by_id[simkl_id] = item
    for change in changes:
        if not isinstance(change, dict):
            continue
        simkl_id = simkl_id_of(change)
        if simkl_id is not None:
            by_id[simkl_id] = _stored(change)
    return [*by_id.values(), *loose]


def _anime_bucket(activities: dict) -> dict:
    bucket = activities.get("anime") if isinstance(activities, dict) else None
    return bucket if isinstance(bucket, dict) else {}


def _record_429(uid: str, error: httpx.HTTPStatusError) -> None:
    from app.services.db.tokens import set_simkl_rate_limited

    if isinstance(error, simkl_api.SimklRateLimitError):
        retry_after = error.retry_after
        error_code = error.error_code
        remaining = error.remaining
    else:
        retry_after = simkl_api.parse_retry_after(error.response.headers.get("Retry-After"))
        error_code = simkl_api._error_code(error.response)
        remaining = simkl_api._parse_int_header(error.response, "x-ratelimit-remaining")
    set_simkl_rate_limited(uid, None, retry_after, error_code=error_code, remaining=remaining)


async def _refresh(uid: str, token: str, entry: dict) -> tuple[list, dict | None]:
    """Bring the cached list up to date. Returns (items, snapshot to save or None to keep the old one)."""
    snapshot = entry.get("snapshot") if isinstance(entry.get("snapshot"), dict) else None
    items = entry.get("items") if isinstance(entry.get("items"), list) else None
    try:
        # Read before fetching: the snapshot anchors the next date_from.
        activities = await simkl_api.get_activities(token)
        if not isinstance(activities, dict) or not isinstance(activities.get("all"), str):
            raise ValueError("Simkl activities without a timestamp")
    except httpx.HTTPStatusError as error:
        if error.response.status_code == 429:
            _record_429(uid, error)
            raise SimklLibraryRateLimitError from error
        activities = None
    except (httpx.RequestError, ValueError, TypeError):
        activities = None

    try:
        if activities is None:
            # No activities: keep serving what we have; with nothing cached, pull once without a snapshot.
            if items is not None:
                return items, None
            return [_stored(item) for item in await simkl_api.get_user_anime_list(token)], None

        if items is None or snapshot is None or not isinstance(snapshot.get("all"), str):
            # Phase 1: the only full pull.
            return [_stored(item) for item in await simkl_api.get_user_anime_list(token)], activities

        if activities["all"] == snapshot["all"]:
            return items, None  # Nothing changed anywhere.

        before, after = _anime_bucket(snapshot), _anime_bucket(activities)
        date_from = snapshot["all"]
        if any(after.get(key) != before.get(key) for key in set(before) | set(after) if key not in _NOT_LIST_BUCKETS):
            items = _merge(items, await simkl_api.get_anime_changes(token, date_from))
        if after.get("rated_at") != before.get("rated_at"):
            # Only rows already on a list matter; a rating on an unlisted show arrives with the list delta.
            listed = {simkl_id_of(item) for item in items}
            changes = [row for row in await simkl_api.get_anime_rating_changes(token, date_from)
                       if simkl_id_of(row) in listed]
            items = _merge(items, changes)
        if after.get("removed_from_list") != before.get("removed_from_list"):
            current = await simkl_api.get_anime_simkl_ids(token)
            items = [item for item in items if simkl_id_of(item) is None or simkl_id_of(item) in current]
        return items, activities
    except httpx.HTTPStatusError as error:
        if error.response.status_code == 429:
            _record_429(uid, error)
            raise SimklLibraryRateLimitError from error
        raise


def _fresh(entry: dict, now: datetime, max_age: timedelta = _FRESH_FOR) -> bool:
    checked_at = entry.get("checked_at")
    return entry.get("format") == _FORMAT and "items" in entry and checked_at is not None and checked_at > now - max_age


def _cached_items(entry: dict) -> list | None:
    if isinstance(entry.get("items"), list) and entry.get("format") == _FORMAT:
        return entry["items"]
    return None


def _should_skip_upstream(uid: str, *, respect_budget: bool) -> bool:
    from app.services.db.tokens import is_simkl_budget_low, simkl_pause_until

    if simkl_pause_until(uid) is not None:
        return True
    if respect_budget and is_simkl_budget_low(uid):
        return True
    return False


async def _uncached(uid: str, token_hint: str, *, respect_budget: bool = False) -> list:
    if _should_skip_upstream(uid, respect_budget=respect_budget):
        raise SimklLibraryRateLimitError("Simkl is paused or over budget")
    try:
        items = await call_with_simkl_token(uid, simkl_api.get_user_anime_list, token_hint=token_hint)
    except httpx.HTTPStatusError as error:
        if error.response.status_code == 429:
            if not isinstance(error, simkl_api.SimklRateLimitError):
                _record_429(uid, error)
            raise SimklLibraryRateLimitError from error
        raise
    return [_stored(item) for item in items]


async def get_simkl_library(
    uid: str,
    token_hint: str,
    *,
    count_strikes: bool = True,
    max_age: timedelta = _FRESH_FOR,
    respect_budget: bool = False,
) -> list:
    """The user's whole Simkl anime list (every status), refreshed at most once per ``max_age`` across workers."""
    now = _now()
    key = {"_id": uid}
    owner = token_hex(16)
    try:
        _ensure_indexes()
        entry = _collection.find_one(key) or {}
        if _fresh(entry, now, max_age):
            return entry["items"]
        if _should_skip_upstream(uid, respect_budget=respect_budget):
            cached = _cached_items(entry)
            if cached is not None:
                return cached
            raise SimklLibraryRateLimitError("Simkl is paused or over budget")
        _collection.update_one(
            {
                **key,
                "$and": [
                    {"$or": [
                        {"checked_at": {"$exists": False}}, {"checked_at": {"$lte": now - max_age}},
                        {"format": {"$ne": _FORMAT}},
                    ]},
                    {"$or": [{"claim_until": {"$exists": False}}, {"claim_until": {"$lte": now}}]},
                ],
            },
            {"$set": {"uid": uid, "claim_owner": owner, "claim_until": now + _CLAIM_FOR}},
            upsert=True,
        )
    except DuplicateKeyError:
        # Another worker is refreshing: wait for its result.
        for _ in range(40):
            entry = _collection.find_one(key) or {}
            if _fresh(entry, now, max_age):
                return entry["items"]
            if _should_skip_upstream(uid, respect_budget=respect_budget):
                cached = _cached_items(entry)
                if cached is not None:
                    return cached
                raise SimklLibraryRateLimitError("Simkl is paused or over budget") from None
            if not entry.get("claim_owner"):
                break
            await asyncio.sleep(0.25)
        cached = _cached_items(entry)
        if cached is not None:
            return cached
        if _should_skip_upstream(uid, respect_budget=respect_budget):
            raise SimklLibraryRateLimitError("Simkl is paused or over budget") from None
        raise SimklLibraryBusyError from None
    except PyMongoError as error:
        logger.warning("Simkl library cache unavailable: %s", type(error).__name__)
        return await _uncached(uid, token_hint, respect_budget=respect_budget)

    claim = {**key, "claim_owner": owner}
    try:
        # Read again in case a predecessor finished between the stale read and the claim.
        entry = _collection.find_one(claim) or {}
        if entry.get("format") != _FORMAT:
            entry = {}
        # Re-check right before calling Simkl in case another worker hit 429 while we claimed.
        if _should_skip_upstream(uid, respect_budget=respect_budget):
            cached = _cached_items(entry)
            if cached is not None:
                return cached
            raise SimklLibraryRateLimitError("Simkl is paused or over budget")
        items, snapshot = await call_with_simkl_token(
            uid, lambda token: _refresh(uid, token, entry), count_strikes=count_strikes, token_hint=token_hint,
        )
        fields = {"items": items, "format": _FORMAT, "checked_at": _now()}
        if snapshot is not None:
            fields["snapshot"] = snapshot
        try:
            _collection.update_one(claim, {"$set": fields})
        except PyMongoError as error:
            logger.warning("Could not cache Simkl library: %s", type(error).__name__)
        return items
    finally:
        try:
            _collection.update_one(claim, {"$unset": {"claim_owner": "", "claim_until": ""}})
        except PyMongoError as error:
            logger.warning("Could not release Simkl library claim: %s", type(error).__name__)


def items_with_status(items: list, status: str | None) -> list:
    """Entries on one list (``dropped`` also covers the older ``notinteresting`` name)."""
    if not status:
        return list(items)
    wanted = simkl_api.normalize_simkl_status(status)
    if wanted not in ("watching", "plantowatch", "completed", "hold", "dropped"):
        wanted = "watching"
    return [
        item for item in items
        if isinstance(item, dict) and simkl_api.normalize_simkl_status(item.get("status") or item.get("list") or "") == wanted
    ]

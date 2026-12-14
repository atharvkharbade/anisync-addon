"""Shared, expiring public anime data and AniList request admission."""

import asyncio
from contextlib import contextmanager, nullcontext
from contextvars import ContextVar
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from time import monotonic

import httpx
from pymongo import UpdateOne
from pymongo.errors import DuplicateKeyError, PyMongoError

from app.api import anilist
from app.services.db import db
from app.services.recommendations.profile import key_staff
from config import Config

anime_features = db.get_collection("anime_features")
anime_recs = db.get_collection("anime_recs")
discovery = db.get_collection("anime_rec_discovery")
quota = db.get_collection("anime_rec_quota")

# Discovery pages ask for 50 titles with tags, staff and relations. AniList often takes 7-10s for
# them, so the 4s default dropped every new theme row. They only run in background rebuilds.
DISCOVERY_TIMEOUT = 15.0
DISCOVERY_PAGE_SIZE = 50
# AniList stops paging after 5,000 results. Rows stop much earlier, once they have enough unseen titles.
MAX_DISCOVERY_PAGES = 100

FEATURE_FIELDS = """
    id idMal genres source format status duration seasonYear season averageScore popularity episodes isAdult
    startDate { year }
    title { english romaji native }
    synonyms coverImage { extraLarge large medium } bannerImage description
    tags { name rank isGeneralSpoiler isMediaSpoiler }
    studios(isMain: true) { nodes { id isAnimationStudio } }
    staff(perPage: 12) { edges { role node { id } } }
    relations { edges { relationType(version: 2) node { id type } } }
"""


# Reasons the current rebuild ran without some AniList data. A degraded rebuild still publishes,
# but goes stale after an hour instead of a day.
_degraded: ContextVar[set | None] = ContextVar("recommendation_rebuild_degraded", default=None)


def mark_degraded(reason: str) -> None:
    reasons = _degraded.get()
    if reasons is not None:
        reasons.add(reason)


def degraded_reasons() -> list[str]:
    return sorted(_degraded.get() or ())


@contextmanager
def tracking_degraded():
    token = _degraded.set(set())
    try:
        yield
    finally:
        _degraded.reset(token)


# Pages after the first, read only when a row still needs unseen titles. Every request still goes
# through the shared per-minute AniList quota.
CONTINUATION_LIMIT = 16
CONTINUATION_RESERVE_SECONDS = 30
_continuation = ContextVar("anilist_continuation_page", default=False)


@contextmanager
def continuation_pages():
    """Count AniList requests made inside against the extra-pages allowance."""
    token = _continuation.set(True)
    try:
        yield
    finally:
        _continuation.reset(token)


@dataclass
class AniListBudget:
    """Admission runs for every HTTP attempt, including retries inside _gql."""

    deadline: float = field(default_factory=lambda: monotonic() + 90)
    attempts: int = 0
    hits: int = 0
    lookups: int = 0
    cold: bool = False

    continuation_attempts: int = 0

    @property
    def limit(self) -> int:
        return 24 if self.cold else 8

    async def before_attempt(self, *, shared_quota: bool = True) -> None:
        if _continuation.get():
            # Extra pages have their own allowance, so they never starve the lookups a rebuild needs,
            # and stop early enough to leave those lookups time.
            await self._admit(
                lambda: self.continuation_attempts < CONTINUATION_LIMIT,
                self.deadline - CONTINUATION_RESERVE_SECONDS,
                "continuation_attempts",
                shared_quota,
            )
            return
        await self._admit(lambda: self.attempts < self.limit, self.deadline, "attempts", shared_quota)

    async def _admit(self, allowed, deadline: float, counter: str, shared_quota: bool) -> None:
        while allowed() and monotonic() < deadline:
            if not shared_quota:
                setattr(self, counter, getattr(self, counter) + 1)
                return
            delay = _claim_attempt()
            if delay is None:
                setattr(self, counter, getattr(self, counter) + 1)
                return
            if monotonic() + delay >= deadline:
                break
            await asyncio.sleep(delay)
        raise anilist.AnilistRecommendationDeferred("AniList recommendation budget exhausted")

    def rate_limited(self, retry_at: datetime) -> None:
        try:
            quota.update_one({"_id": "anilist"}, {"$max": {"retry_at": retry_at}})
        except PyMongoError as error:
            raise anilist.AnilistRecommendationDeferred("AniList quota unavailable") from error
        if (retry_at - datetime.now(UTC)).total_seconds() + monotonic() >= self.deadline:
            raise anilist.AnilistRecommendationDeferred("AniList cooldown exceeds rebuild budget")


def _claim_attempt() -> float | None:
    now = datetime.now(UTC).replace(tzinfo=None)
    cutoff = now - timedelta(minutes=1)
    recent = {
        "$filter": {
            "input": {"$ifNull": ["$attempts", []]},
            "as": "attempt",
            "cond": {"$gt": ["$$attempt", cutoff]},
        }
    }
    try:
        result = quota.update_one(
            {
                "_id": "anilist",
                "$expr": {
                    "$and": [
                        {"$lt": [{"$size": recent}, Config.ANILIST_REC_ATTEMPTS_PER_MINUTE]},
                        {"$lte": [{"$ifNull": ["$retry_at", now]}, now]},
                    ]
                },
            },
            [{"$set": {"attempts": {"$concatArrays": [recent, [now]]}}}],
        )
        if result.matched_count:
            return None
        current = quota.find_one({"_id": "anilist"})
        if current is None:
            try:
                quota.insert_one({"_id": "anilist", "attempts": [now]})
                return None
            except DuplicateKeyError:
                current = quota.find_one({"_id": "anilist"}) or {}
    except PyMongoError as error:
        raise anilist.AnilistRecommendationDeferred("AniList quota unavailable") from error

    attempts = [attempt for attempt in current.get("attempts", []) if attempt > cutoff]
    retry_at = current.get("retry_at") or now
    if len(attempts) >= Config.ANILIST_REC_ATTEMPTS_PER_MINUTE:
        retry_at = max(retry_at, attempts[-Config.ANILIST_REC_ATTEMPTS_PER_MINUTE] + timedelta(minutes=1))
    return max(0.05, (retry_at - now).total_seconds())


def cache_stats(hits: int, total: int, *, cold_on_miss: bool = True) -> None:
    budget = anilist.recommendation_attempt_budget.get()
    if budget is not None:
        budget.hits += hits
        budget.lookups += total
        budget.cold |= cold_on_miss and hits < total


def cached_seed_docs(keys: list[str]) -> dict[str, dict]:
    now = datetime.now(UTC)
    cached = (
        {doc["_id"]: doc for doc in anime_recs.find({"_id": {"$in": keys}, "expires_at": {"$gt": now}})}
        if keys
        else {}
    )
    cache_stats(len(cached), len(keys), cold_on_miss=any(key.startswith("anilist:") for key in keys))
    return cached


def cached_seed_rows(keys: list[str]) -> dict[str, list[dict]]:
    return {key: doc["items"] for key, doc in cached_seed_docs(keys).items()}


def save_seed_rows(rows: dict[str, list[dict]], pages: dict[str, dict] | None = None, *, days: int = 7) -> None:
    """``pages`` maps a key to its paging state (``pages``, ``per_page``, ``has_next``) for paged sources."""
    if rows:
        expires_at = datetime.now(UTC) + timedelta(days=days)
        anime_recs.bulk_write(
            [
                UpdateOne(
                    {"_id": key},
                    {"$set": {"items": items, "expires_at": expires_at, **((pages or {}).get(key) or {})}},
                    upsert=True,
                )
                for key, items in rows.items()
            ]
        )


async def get_features(ids: list[int], *, by_mal: bool = False, max_batches: int = 4) -> dict[int, dict]:
    ids = list(dict.fromkeys(ids))
    field_name = "mal_id" if by_mal else "_id"
    now = datetime.now(UTC)
    cached = {}
    if ids:
        for doc in anime_features.find({field_name: {"$in": ids}, "expires_at": {"$gt": now}}):
            media = doc["media"]
            if media is not None or doc[field_name] not in cached:
                cached[doc[field_name]] = media
    cache_stats(len(cached), len(ids))
    missing = [anime_id for anime_id in ids if anime_id not in cached][: 50 * max_batches]
    filter_name = "idMal_in" if by_mal else "id_in"
    query = f"""
        query ($ids: [Int]) {{
            Page(perPage: 50) {{ media(type: ANIME, {filter_name}: $ids) {{ {FEATURE_FIELDS} }} }}
        }}
    """
    for start in range(0, len(missing), 50):
        batch = missing[start : start + 50]
        try:
            response = await anilist._gql(None, query, {"ids": batch})
        except (anilist.AnilistRecommendationDeferred, httpx.HTTPError):
            # Carry on with the cached features; MAL/Jikan fill in where they can.
            mark_degraded("features")
            break
        page = (response.get("data") or {}).get("Page")
        if response.get("errors") or not isinstance(page, dict) or not isinstance(page.get("media"), list):
            mark_degraded("features")
            break
        media = [item for item in page["media"] if item and item.get("id")]
        media = [clean_features(item) for item in media]
        save_features(media)
        result_key = "idMal" if by_mal else "id"
        found = {item[result_key]: item for item in media if item.get(result_key)}
        cached.update(found)
        unanswered = set(batch) - found.keys()
        if unanswered:
            expires_at = now + timedelta(days=1)
            anime_features.bulk_write(
                [
                    UpdateOne(
                        {"_id": f"missing-mal:{key}" if by_mal else key},
                        {"$set": {"media": None, "mal_id": key if by_mal else None, "expires_at": expires_at}},
                        upsert=True,
                    )
                    for key in unanswered
                ]
            )
    return {key: media for key, media in cached.items() if media is not None}


def clean_features(media: dict) -> dict:
    return {
        **media,
        "tags": [
            tag
            for tag in media.get("tags") or []
            if tag and not (tag.get("isGeneralSpoiler") or tag.get("isMediaSpoiler"))
        ],
        "staff": {
            "edges": [edge for edge in (media.get("staff") or {}).get("edges") or [] if edge and key_staff(edge)]
        },
    }


async def get_discovery(key: str, query: str, variables: dict, pages: tuple[tuple[str, ...], ...]) -> list[dict]:
    now = datetime.now(UTC)
    cached = discovery.find_one({"_id": key, "expires_at": {"$gt": now}})
    cache_stats(int(cached is not None), 1, cold_on_miss=False)
    if cached is not None:
        return cached["items"]
    response = await anilist._gql(None, query, variables, timeout=DISCOVERY_TIMEOUT)
    if response.get("errors") or not response.get("data"):
        raise anilist.AnilistRecommendationDeferred("Incomplete AniList discovery response")
    output = []
    for path in pages:
        page = response["data"]
        for segment in path:
            page = page.get(segment) if isinstance(page, dict) else None
        if not isinstance(page, list):
            raise anilist.AnilistRecommendationDeferred("Incomplete AniList discovery page")
        output.extend(clean_features(item) for item in page if item and item.get("id"))
    save_features(output)
    discovery.update_one(
        {"_id": key},
        {"$set": {"items": output, "expires_at": now + timedelta(days=1)}},
        upsert=True,
    )
    return output


def _walk(data, path: tuple[str, ...]):
    for segment in path:
        data = data.get(segment) if isinstance(data, dict) else None
    return data


async def get_discovery_page(
    key: str, query: str, variables: dict, page_path: tuple[str, ...], items_key: str, page: int,
) -> tuple[list[dict], bool]:
    """One cached page of a paged discovery query: ``(items, has_next_page)``.

    The query takes ``$page`` and ``$perPage`` and selects ``pageInfo { hasNextPage }`` next to its items.
    """
    page_key = f"{key}:page:{page}"
    now = datetime.now(UTC)
    cached = discovery.find_one({"_id": page_key, "expires_at": {"$gt": now}})
    cache_stats(int(cached is not None), 1, cold_on_miss=False)
    if cached is not None:
        return cached["items"], bool(cached.get("has_next"))
    response = await anilist._gql(
        None, query, {**variables, "page": page, "perPage": DISCOVERY_PAGE_SIZE}, timeout=DISCOVERY_TIMEOUT,
    )
    if response.get("errors") or not response.get("data"):
        raise anilist.AnilistRecommendationDeferred("Incomplete AniList discovery response")
    container = _walk(response["data"], page_path)
    items = container.get(items_key) if isinstance(container, dict) else None
    if not isinstance(items, list):
        raise anilist.AnilistRecommendationDeferred("Incomplete AniList discovery page")
    output = [clean_features(item) for item in items if item and item.get("id")]
    has_next = bool((container.get("pageInfo") or {}).get("hasNextPage")) and bool(items)
    save_features(output)
    discovery.update_one(
        {"_id": page_key},
        {"$set": {"items": output, "has_next": has_next, "expires_at": now + timedelta(days=1)}},
        upsert=True,
    )
    return output, has_next


async def collect_discovery(
    key: str, query: str, variables: dict, page_path: tuple[str, ...], items_key: str, enough, fallback=None,
) -> list[dict]:
    """Read pages until ``enough(items)`` is true or AniList has no more.

    Heavy watchers have seen most of the first pages, so a fixed page count leaves their rows empty.
    When AniList or the rebuild budget stops us part way, keep what was read; the pages are cached,
    so the next rebuild continues from there.
    """
    items = []
    for page in range(1, MAX_DISCOVERY_PAGES + 1):
        try:
            with continuation_pages() if page > 1 else nullcontext():
                batch, has_next = await get_discovery_page(key, query, variables, page_path, items_key, page)
        except (anilist.AnilistRecommendationDeferred, httpx.HTTPError):
            if items:
                return items
            if fallback is None:
                raise
            # AniList can't answer at all: ``fallback(enough)`` searches elsewhere (Jikan).
            mark_degraded("discovery")
            return await fallback(enough)
        items.extend(batch)
        if not has_next or enough(items):
            break
    return items


def save_features(media: list[dict]) -> None:
    if media:
        expires_at = datetime.now(UTC) + timedelta(days=30)
        anime_features.bulk_write(
            [
                UpdateOne(
                    {"_id": item["id"]},
                    {
                        "$set": {
                            "media": item,
                            "mal_id": item.get("idMal"),
                            "expires_at": expires_at,
                        }
                    },
                    upsert=True,
                )
                for item in {entry["id"]: entry for entry in media}.values()
            ]
        )

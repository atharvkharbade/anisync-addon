"""Shared, expiring public anime data and AniList request admission."""

import asyncio
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from time import monotonic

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


@dataclass
class AniListBudget:
    """Admission runs for every HTTP attempt, including retries inside _gql."""

    deadline: float = field(default_factory=lambda: monotonic() + 90)
    attempts: int = 0
    hits: int = 0
    lookups: int = 0
    cold: bool = False

    @property
    def limit(self) -> int:
        return 24 if self.cold else 8

    async def before_attempt(self, *, shared_quota: bool = True) -> None:
        while self.attempts < self.limit and monotonic() < self.deadline:
            if not shared_quota:
                self.attempts += 1
                return
            delay = _claim_attempt()
            if delay is None:
                self.attempts += 1
                return
            if monotonic() + delay >= self.deadline:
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


def cached_seed_rows(keys: list[str]) -> dict[str, list[dict]]:
    now = datetime.now(UTC)
    cached = (
        {doc["_id"]: doc["items"] for doc in anime_recs.find({"_id": {"$in": keys}, "expires_at": {"$gt": now}})}
        if keys
        else {}
    )
    cache_stats(len(cached), len(keys), cold_on_miss=any(key.startswith("anilist:") for key in keys))
    return cached


def save_seed_rows(rows: dict[str, list[dict]]) -> None:
    if rows:
        expires_at = datetime.now(UTC) + timedelta(days=7)
        anime_recs.bulk_write(
            [
                UpdateOne({"_id": key}, {"$set": {"items": items, "expires_at": expires_at}}, upsert=True)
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
        response = await anilist._gql(None, query, {"ids": batch})
        page = (response.get("data") or {}).get("Page")
        if response.get("errors") or not isinstance(page, dict) or not isinstance(page.get("media"), list):
            raise anilist.AnilistRecommendationDeferred("Incomplete AniList feature response")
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
    response = await anilist._gql(None, query, variables)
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

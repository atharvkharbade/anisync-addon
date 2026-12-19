import asyncio
import re
from datetime import UTC, datetime, timedelta
from urllib.parse import quote

import httpx

from app.lib.log import get_logger
from app.services.db import db
from app.services.db.write_leases import claim_write_lease, release_write_lease, renew_write_lease
from app.services.http import get_client
from config import Config

logger = get_logger("animeschedule")
API_URL = "https://animeschedule.net/api/v3"
SYNC_KEY = "animeschedule_sync"
SYNC_INTERVAL = timedelta(hours=1)
LEASE_SECONDS = 120
ROUTE_TTL = timedelta(days=30)
MAX_LOOKUPS = 100
LOOKUP_INTERVAL = 0.6
EPISODE_KEY = ("route", "air_type", "episode")


def _utc(value):
    if isinstance(value, datetime):
        return value.astimezone(UTC) if value.tzinfo else value.replace(tzinfo=UTC)
    if not isinstance(value, str) or "T" not in value:
        return None
    try:
        parsed = datetime.fromisoformat(value)
        return parsed.astimezone(UTC) if parsed.tzinfo and parsed.year > 1 else None
    except (ValueError, OverflowError):
        return None


def _week_start(now):
    return now.replace(hour=0, minute=0, second=0, microsecond=0) - timedelta(days=now.weekday())


def _week_params(start):
    iso = start.isocalendar()
    return {"tz": "UTC", "week": iso.week, "year": iso.year}


def timetable_requests(now):
    # Last week gives the anchors that this week's moves and delays need.
    this_week = _week_start(now)
    last_week = this_week - timedelta(weeks=1)
    next_week = this_week + timedelta(weeks=1)
    return (
        (last_week, _week_params(last_week)),
        (this_week, {"tz": "UTC"}),
        (next_week, _week_params(next_week)),
    )


def parse_timetable_entry(entry):
    if not isinstance(entry, dict):
        return []
    route, air_type = entry.get("route"), entry.get("airType")
    if not isinstance(route, str) or not route or air_type not in ("raw", "sub", "dub"):
        return []
    last = entry.get("episodeNumber")
    first = entry.get("subtractedEpisodeNumber")
    if first is None or (type(first) is int and first == 0):
        first = last
    if type(last) is not int or type(first) is not int or not 1 <= first <= last < first + 26:
        return []
    at = _utc(entry.get("episodeDate"))
    if at is None:
        return []
    delayed = entry.get("airingStatus") == "delayed-air"
    delay_from = _utc(entry.get("delayedFrom"))
    until = _utc(entry.get("delayedUntil"))
    if not delayed and delay_from and until and delay_from <= at < until:
        return []
    return [
        {
            "route": route, "air_type": air_type, "episode": episode,
            "kind": "delayed" if delayed else "time", "at": at, "until": until if delayed else None,
            "batch": first < last, "batch_start": first, "batch_end": last,
        }
        for episode in range(first, last + 1)
    ]


def _site_anime_id(value, domain):
    if not isinstance(value, str):
        return None
    match = re.match(rf"^(?:https?://)?(?:www\.)?{re.escape(domain)}/anime/([1-9]\d*)(?:[/?#]|$)", value)
    return match[1] if match else None


def _route_mapping(payload, now):
    websites = payload.get("websites") or {}
    if not isinstance(websites, dict):
        websites = {}
    mal_id = _site_anime_id(websites.get("mal"), "myanimelist.net")
    anilist_id = _site_anime_id(websites.get("aniList"), "anilist.co")
    if not mal_id and anilist_id:
        mapping = db.fribb_mappings.find_one({"anilist_id": anilist_id}, {"mal_id": 1})
        mapped_id = (mapping or {}).get("mal_id")
        if mapped_id:
            mal_id = str(mapped_id)
    return {
        "mal_id": mal_id, "anilist_id": anilist_id, "premier": _utc(payload.get("premier")),
        "sub_premier": _utc(payload.get("subPremier")), "fetched_at": now,
    }


def _ensure_indexes():
    db.animeschedule_routes.create_index("route", unique=True)
    db.animeschedule_episodes.create_index([(field, 1) for field in EPISODE_KEY], unique=True)
    db.animeschedule_episodes.create_index("mal_id")
    db.animeschedule_episodes.create_index("expire_at", expireAfterSeconds=0)
    db.animeschedule_dub_ids.create_index("mal_id", unique=True)


async def _fetch(client, path, *, params=None):
    try:
        response = await client.get(
            f"{API_URL}{path}", params=params,
            headers={"Authorization": f"Bearer {Config.ANIMESCHEDULE_TOKEN}"}, timeout=10,
        )
        remaining = response.headers.get("x-ratelimit-remaining", "")
        remaining = int(remaining) if remaining.isdecimal() else None
        if response.status_code == 429:
            return None, 0
        return (response.json() if response.status_code == 200 else None), remaining
    except (httpx.HTTPError, ValueError):
        return None, None


async def _resolve_routes(client, routes, now, remaining, renew):
    mappings = {
        doc["route"]: doc for doc in await asyncio.to_thread(
            lambda: list(db.animeschedule_routes.find({"route": {"$in": routes}}))
        )
    }
    lookups = 0
    # Resolve newly seen routes before refreshing mappings we can still use.
    for route in sorted(routes, key=lambda route: (route in mappings, route)):
        cached = mappings.get(route)
        fetched_at = _utc(cached.get("fetched_at")) if cached else None
        if fetched_at and now - fetched_at < ROUTE_TTL:
            continue
        if lookups >= MAX_LOOKUPS or (remaining is not None and remaining < 10):
            break
        if lookups:
            await asyncio.sleep(LOOKUP_INTERVAL)
        await renew()
        payload, remaining = await _fetch(client, f"/anime/{quote(route, safe='')}")
        lookups += 1
        if not isinstance(payload, dict):
            continue
        mapping = await asyncio.to_thread(_route_mapping, payload, now)
        await asyncio.to_thread(
            db.animeschedule_routes.update_one, {"route": route}, {"$set": mapping}, upsert=True,
        )
        mappings[route] = mapping
    return mappings


def _store_timetables(rows, weeks, mappings, now):
    episodes = db.animeschedule_episodes
    selected = {}
    dub_ids = set()
    for row in rows:
        mapping = mappings.get(row["route"]) or {}
        mal_id = mapping.get("mal_id")
        if not mal_id:
            continue
        air_type = row["air_type"]
        if air_type == "dub":
            dub_ids.add(int(mal_id))
            continue
        key = tuple(row[field] for field in EPISODE_KEY)
        # A resumed episode can appear alongside its old delayed slot.
        existing = selected.get(key)
        if existing and existing["kind"] == "time" and row["kind"] == "delayed":
            continue
        selected[key] = {
            **row, "mal_id": mal_id, "seen_at": now, "evidence_only": False,
            "premiere": mapping.get("premier" if air_type == "raw" else "sub_premier"),
            "expire_at": (now + timedelta(days=14) if row["kind"] == "delayed" else row["at"] + timedelta(days=30)),
        }
    for key, doc in selected.items():
        episodes.update_one(dict(zip(EPISODE_KEY, key, strict=True)), {"$set": doc}, upsert=True)

    # Keep the evidence for active markers, including markers missing from this run.
    for marker in episodes.find({"kind": "delayed", "expire_at": {"$gt": now}}):
        episodes.update_many(
            {
                "route": marker["route"], "air_type": marker["air_type"], "kind": "time",
                "episode": {"$gte": marker["episode"] - 3, "$lt": marker["episode"]},
            },
            {"$max": {"expire_at": marker["expire_at"], "anchor_until": marker["expire_at"]}},
        )
    for start in weeks:
        missing = {
            "kind": "time", "at": {"$gte": start, "$lt": start + timedelta(weeks=1)},
            "seen_at": {"$lt": now},
        }
        episodes.update_many(
            {**missing, "anchor_until": {"$gt": now}}, {"$set": {"evidence_only": True}},
        )
        episodes.delete_many({
            **missing, "$or": [{"anchor_until": {"$exists": False}}, {"anchor_until": {"$lte": now}}],
        })
    for mal_id in dub_ids:
        db.animeschedule_dub_ids.update_one(
            {"mal_id": mal_id}, {"$setOnInsert": {"first_seen": now}, "$set": {"last_seen": now}}, upsert=True,
        )


async def sync_animeschedule():
    if not Config.ANIMESCHEDULE_TOKEN:
        return
    collection = db.animeschedule_meta
    owner = await asyncio.to_thread(claim_write_lease, SYNC_KEY, LEASE_SECONDS, collection=collection)
    if not owner:
        return

    async def renew():
        if not await asyncio.to_thread(renew_write_lease, SYNC_KEY, owner, LEASE_SECONDS, collection=collection):
            raise RuntimeError("AnimeSchedule sync lease expired")

    try:
        now = datetime.now(UTC)
        now = now.replace(microsecond=now.microsecond // 1000 * 1000)
        record = await asyncio.to_thread(collection.find_one, {"_id": SYNC_KEY})
        previous = _utc((record or {}).get("last_attempt_at"))
        if previous and now - previous < SYNC_INTERVAL:
            return
        await asyncio.to_thread(collection.update_one, {"_id": SYNC_KEY}, {"$set": {"last_attempt_at": now}})
        await asyncio.to_thread(_ensure_indexes)
        client = get_client()
        rows, weeks = [], []
        remaining = None
        for week, params in timetable_requests(now):
            await renew()
            if remaining == 0:
                logger.warning("AnimeSchedule rate limit reached before fetching week %s", week.date())
                break
            payload, remaining = await _fetch(client, "/timetables/all", params=params)
            if not isinstance(payload, list):
                logger.warning("Could not fetch AnimeSchedule timetable for week %s", week.date())
                continue
            weeks.append(week)
            for entry in payload:
                rows.extend(parse_timetable_entry(entry))
        if weeks:
            mappings = await _resolve_routes(client, sorted({row["route"] for row in rows}), now, remaining, renew)
            await renew()
            write = asyncio.create_task(asyncio.to_thread(_store_timetables, rows, weeks, mappings, now))
            try:
                await asyncio.shield(write)
            except asyncio.CancelledError:
                # Keep the lease until the snapshot write finishes.
                await write
                raise
    finally:
        await asyncio.to_thread(release_write_lease, SYNC_KEY, owner, collection=collection)


async def refresh_animeschedule_loop():
    while Config.ANIMESCHEDULE_TOKEN:
        try:
            await sync_animeschedule()
        except Exception as exc:
            logger.warning("AnimeSchedule sync failed: %s", type(exc).__name__)
        await asyncio.sleep(SYNC_INTERVAL.total_seconds())


def get_episode_schedule(mal_id):
    try:
        return list(db.animeschedule_episodes.find({
            "mal_id": str(mal_id), "air_type": {"$in": ["raw", "sub"]},
            "expire_at": {"$gt": datetime.now(UTC)},
        }))
    except Exception as exc:
        logger.warning("Could not read AnimeSchedule episodes: %s", type(exc).__name__)
        return []

import asyncio
import json
from collections import Counter
from datetime import UTC, datetime, timedelta
from functools import lru_cache
from pathlib import Path

import httpx

from app.lib.afl import SHOW_LINK, Episode, parse_show
from app.lib.log import get_logger
from app.services.afl_gate import CRAWL_KEY, AFLCrawlGate, CrawlLeaseLost
from app.services.db import db

logger = get_logger("meta")
_MAP_PATH = Path(__file__).resolve().parents[1] / "data" / "animefillerlist_map.json"
_WEEK = timedelta(days=7)
_VALID_TYPES = frozenset({"canon", "mixed", "filler"})


@lru_cache(maxsize=1)
def load_afl_map() -> tuple[dict, dict]:
    try:
        source = json.loads(_MAP_PATH.read_text())
        if source.get("version") != 1:
            raise ValueError("unsupported AFL map version")
        shows = {}
        by_mal = {}
        for slug, show in source["shows"].items():
            if show.get("status") not in {"auto", "checked"}:
                continue
            if not SHOW_LINK.fullmatch(f"/shows/{slug}") or not show.get("entries"):
                raise ValueError(f"invalid AFL show {slug}")
            entries = show["entries"]
            previous_end = 0
            for index, entry in enumerate(entries):
                mal_id = str(entry["mal_id"])
                start = entry["afl_start"]
                airing = entry.get("airing") is True
                count = entry.get("episodes")
                if not mal_id.isascii() or not mal_id.isdecimal() or int(mal_id) < 1:
                    raise ValueError(f"invalid MAL id in AFL show {slug}")
                if (
                    type(start) is not int or start <= previous_end
                    or (airing and (index != len(entries) - 1 or count is not None))
                    or (not airing and (type(count) is not int or count < 1))
                ):
                    raise ValueError(f"invalid AFL episode range for MAL {mal_id}")
                if mal_id in by_mal:
                    raise ValueError(f"duplicate AFL entry for MAL {mal_id}")
                previous_end = start + (count or 1) - 1
                by_mal[mal_id] = slug
            shows[slug] = entries
        return shows, by_mal
    except FileNotFoundError:
        return {}, {}
    except (OSError, ValueError, AttributeError, KeyError, TypeError) as exc:
        logger.error("Could not load AFL map: %s", exc)
        return {}, {}


def get_afl_episode_types(mal_id: str) -> dict[int, str] | None:
    mal_id = str(mal_id)
    slug = load_afl_map()[1].get(mal_id)
    if not slug:
        return None
    try:
        doc = db.afl_episode_types.find_one({"mal_id": mal_id, "slug": slug}, {"types": 1})
        if doc:
            types = {
                int(number): kind for number, kind in (doc.get("types") or {}).items()
                if number.isascii() and number.isdecimal() and isinstance(kind, str) and kind in _VALID_TYPES
            }
            return types or None
    except Exception as exc:
        logger.warning("Could not read AFL episode types: %s", type(exc).__name__)
    return None


def _entry_types(entry: dict, rows: list[Episode]) -> dict[str, str] | None:
    start = entry["afl_start"]
    airing = entry.get("airing") is True
    end = max(row.number for row in rows) if airing else start + entry["episodes"] - 1
    matches = [row for row in rows if start <= row.number <= end]
    counts = Counter(row.number for row in matches)
    if not matches or len(counts) != end - start + 1 or len(counts) != len(matches):
        return None
    return {str(row.number - start + 1): row.kind for row in matches}


def _store_show(slug: str, entries: list[dict], rows: list[Episode]) -> bool:
    fully_valid = True
    for entry in entries:
        mal_id = str(entry["mal_id"])
        types = _entry_types(entry, rows)
        if not types:
            fully_valid = False
            continue
        if entry.get("airing") is True:
            previous = db.afl_episode_types.find_one({"mal_id": mal_id, "slug": slug}, {"types": 1})
            if previous and len(types) < len(previous.get("types") or {}):
                fully_valid = False
                continue
        db.afl_episode_types.update_one(
            {"mal_id": mal_id},
            {"$set": {"slug": slug, "types": types, "fetched_at": datetime.now(UTC)}},
            upsert=True,
        )
    return fully_valid


def _refresh_due() -> bool:
    record = db.afl_meta.find_one({"_id": CRAWL_KEY}, {"last_full_run": 1})
    previous = (record or {}).get("last_full_run")
    return not previous or datetime.now(UTC) - previous.replace(tzinfo=UTC) >= _WEEK


async def refresh_afl_if_due() -> bool:
    shows, _ = load_afl_map()
    if not shows or not await asyncio.to_thread(_refresh_due):
        return False
    gate = AFLCrawlGate(db.afl_meta)
    if not await gate.acquire():
        return False
    try:
        if not await asyncio.to_thread(_refresh_due):
            return False
        failed = 0
        async with httpx.AsyncClient() as client:
            for slug, entries in shows.items():
                try:
                    _, rows = parse_show(await gate.fetch(client, f"/shows/{slug}"))
                    await gate.renew()
                    if await asyncio.to_thread(_store_show, slug, entries, rows):
                        continue
                    logger.warning("Incomplete AFL episode range for %s", slug)
                except (httpx.HTTPError, ValueError) as exc:
                    logger.warning("Could not refresh AFL show %s: %s", slug, type(exc).__name__)
                failed += 1
        if failed * 5 > len(shows):
            logger.error("AFL layout may have changed: %d of %d shows failed", failed, len(shows))
        await gate.renew()
        now = datetime.now(UTC)
        result = await asyncio.to_thread(
            db.afl_meta.update_one,
            {"_id": CRAWL_KEY, "lease_owner": gate.owner, "lease_until": {"$gt": now}},
            {"$set": {"last_full_run": now}},
        )
        return bool(result.matched_count)
    except CrawlLeaseLost:
        logger.warning("AFL refresh stopped after losing its lease")
        return False
    finally:
        await gate.release()


async def refresh_afl_loop() -> None:
    while True:
        try:
            await refresh_afl_if_due()
        except Exception:
            logger.exception("AFL refresh failed")
        await asyncio.sleep(6 * 3600)

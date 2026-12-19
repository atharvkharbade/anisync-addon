import asyncio
from datetime import UTC, datetime, timedelta

from app.services.db import db
from app.services.db.write_leases import claim_write_lease, release_write_lease, renew_write_lease

AFL_BASE = "https://www.animefillerlist.com"
AFL_USER_AGENT = "AniSync (+https://anisync.qzz.io)"
CRAWL_KEY = "afl_crawl"
CRAWL_DELAY = timedelta(seconds=10)
LEASE_SECONDS = 120


class CrawlLeaseLost(RuntimeError):
    pass


def _utcnow() -> datetime:
    return datetime.now(UTC).replace(tzinfo=None)


class AFLCrawlGate:
    def __init__(self, collection=None):
        self.collection = db.afl_meta if collection is None else collection
        self.owner = None

    async def acquire(self, *, wait=False) -> bool:
        while True:
            self.owner = await asyncio.to_thread(
                claim_write_lease, CRAWL_KEY, LEASE_SECONDS, collection=self.collection,
            )
            if self.owner or not wait:
                return bool(self.owner)
            await asyncio.sleep(10)

    async def release(self) -> None:
        if self.owner:
            await asyncio.to_thread(release_write_lease, CRAWL_KEY, self.owner, collection=self.collection)
            self.owner = None

    async def renew(self) -> None:
        if not self.owner or not await asyncio.to_thread(
            renew_write_lease, CRAWL_KEY, self.owner, LEASE_SECONDS, collection=self.collection,
        ):
            raise CrawlLeaseLost("AFL crawl lease lost")

    async def reserve(self) -> None:
        # A missed slot (early wake-up) waits again; a lost lease stops the run in renew().
        for _ in range(5):
            record = await asyncio.to_thread(self.collection.find_one, {"_id": CRAWL_KEY})
            previous = (record or {}).get("last_request_at")
            if previous:
                delay = (previous.replace(tzinfo=None) + CRAWL_DELAY - _utcnow()).total_seconds()
                if delay > 0:
                    await asyncio.sleep(delay + 0.01)
            await self.renew()
            now = _utcnow()
            timestamp = now + timedelta(microseconds=(-now.microsecond) % 1000)
            result = await asyncio.to_thread(
                self.collection.update_one,
                {
                    "_id": CRAWL_KEY, "lease_owner": self.owner, "lease_until": {"$gt": now},
                    "$or": [
                        {"last_request_at": {"$exists": False}},
                        {"last_request_at": {"$lte": now - CRAWL_DELAY}},
                    ],
                },
                {"$set": {"last_request_at": timestamp}},
            )
            if result.matched_count:
                return
        raise CrawlLeaseLost("AFL request slot unavailable")

    async def fetch(self, client, path: str) -> str:
        await self.reserve()
        try:
            response = await client.get(
                AFL_BASE + path, headers={"User-Agent": AFL_USER_AGENT},
                follow_redirects=False, timeout=20.0,
            )
            response.raise_for_status()
            return response.text
        finally:
            now = _utcnow()
            timestamp = now + timedelta(microseconds=(-now.microsecond) % 1000)
            await asyncio.to_thread(
                self.collection.update_one,
                {"_id": CRAWL_KEY, "lease_owner": self.owner, "lease_until": {"$gt": now}},
                {"$max": {"last_request_at": timestamp}},
            )

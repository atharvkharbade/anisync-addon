"""Catalog formatting runs in a worker thread; its background warm-ups must still start on the event loop."""
import tests  # noqa: F401  isort: skip

import asyncio
import unittest
from unittest.mock import patch

import app.lib.meta_providers as mp


class TestBackgroundWarmupsFromThread(unittest.IsolatedAsyncioTestCase):
    async def test_schedule_from_worker_thread_runs_on_loop(self):
        ran = asyncio.Event()

        async def warm(batch):
            ran.set()

        mp.BG_LOOP.set(asyncio.get_running_loop())
        await asyncio.to_thread(mp._schedule_bg, lambda: warm([1]))
        await asyncio.wait_for(ran.wait(), 2)

    async def test_schedule_on_loop_thread(self):
        ran = asyncio.Event()

        async def warm():
            ran.set()

        mp._schedule_bg(warm)
        await asyncio.wait_for(ran.wait(), 2)

    def test_no_loop_known_is_a_silent_noop(self):
        import contextvars
        ctx = contextvars.Context()
        ctx.run(mp._schedule_bg, lambda: (_ for _ in ()).throw(AssertionError("must not create the coroutine")))

    async def test_enrichment_in_thread_queues_missing_artwork_warmups(self):
        """The real enrichment, run through format_catalog_metas_async, reaches the warm-up scheduler from the thread."""
        from app.routes.catalog.formatting import format_catalog_metas_async

        scheduled = []
        real = mp._schedule_bg

        def spy(make_coro):
            scheduled.append(make_coro)

        metas = [{"id": "kitsu:999999901", "type": "anime", "name": "X", "poster": "http://p", "anilist_id": "999999901", "mal_id": "999999901"}]
        with patch.object(mp, "_schedule_bg", spy):
            await format_catalog_metas_async(metas, {"title_language": "english"}, "anime", "anisync_trending")
        self.assertTrue(scheduled, "unknown show should queue an ani.zip warm-up")
        self.assertIs(mp._schedule_bg, real)


if __name__ == "__main__":
    unittest.main()

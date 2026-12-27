import tests  # noqa: F401  isort: skip

import unittest
from copy import deepcopy
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock, MagicMock, patch

from app.api.stremio import AddonCollection
from app.lib.addon_url import owns_manifest_url
from app.services import stremio_catalog_push as push
from config import Config

USER = {"uid": "uid-example", "manifest_token": "private-token", "allow_legacy_uid": False}
GRANT = {"_id": USER["uid"], "link_id": "link", "auth_key": "key", "push_request": "request"}
OWNED = {
    "manifest": {"id": "com.anisync.stremio", "catalogs": [], "description": "leave alone"},
    "transportUrl": "https://legacy.test/private-token/manifest.json",
    "flags": {"protected": True},
}
CATALOGS = [{"type": "anime", "id": "one", "name": "Changed"}]


class PushTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        for item in (
            patch.object(Config, "PROTOCOL", "https"),
            patch.object(Config, "REDIRECT_URL", "anime.test"),
            patch.object(Config, "ADDON_LEGACY_HOSTS", ("legacy.test",)),
        ):
            item.start()
            self.addCleanup(item.stop)

    def test_exact_authority_token_path_and_optional_legacy_uid(self):
        self.assertTrue(owns_manifest_url(OWNED["transportUrl"], USER))
        self.assertTrue(owns_manifest_url("stremio://anime.test/private-token/manifest.json", USER, stremio_scheme=True))
        for url in (
            "https://other.test/private-token/manifest.json", "https://anime.test:8443/private-token/manifest.json",
            "https://legacy.test/uid-example/manifest.json", "https://anime.test/private-token/manifest.json?x=1",
            "https://anime.test/other/private-token/manifest.json", "https://anime.test@evil.test/private-token/manifest.json",
        ):
            self.assertFalse(owns_manifest_url(url, USER), url)
        self.assertTrue(owns_manifest_url("https://legacy.test/uid-example/manifest.json", USER | {"allow_legacy_uid": True}))

    async def test_push_changes_only_own_catalogs(self):
        other = {"manifest": {"id": "com.anisync.stremio", "catalogs": []}, "transportUrl": "https://anime.test/theirs/manifest.json"}
        entries = [other, OWNED]
        with (
            patch.object(push.stremio, "addon_collection_get", AsyncMock(side_effect=[
                AddonCollection(entries, 100), AddonCollection(deepcopy(entries), 100),
            ])) as read,
            patch.object(push.stremio, "addon_collection_set", AsyncMock()) as write,
            patch.object(push, "grants") as collections,
        ):
            collections.return_value.find_one.return_value = {"_id": GRANT["_id"]}
            result = await push._push(GRANT, USER, CATALOGS)
        self.assertEqual(result, ("pushed", push._digest(CATALOGS)))
        self.assertEqual(read.await_count, 2)
        submitted = write.await_args.args[1]
        self.assertEqual(submitted, [other, OWNED | {"manifest": OWNED["manifest"] | {"catalogs": CATALOGS}}])
        self.assertEqual(entries[1]["manifest"]["catalogs"], [])

    async def test_skip_ambiguous_unchanged_and_external_edit(self):
        for entries, updated, timestamp, expected in (
            ([OWNED, OWNED], [], 100, "ambiguous"),
            ([OWNED | {"manifest": OWNED["manifest"] | {"catalogs": CATALOGS}}], [], 100, "unchanged"),
            ([OWNED], [OWNED, {"manifest": {"id": "another"}}], 100, "collection_changed"),
            ([OWNED], [OWNED], 101, "collection_changed"),
        ):
            with (
                self.subTest(expected=expected),
                patch.object(push.stremio, "addon_collection_get", AsyncMock(side_effect=[
                    AddonCollection(entries, 100), AddonCollection(updated, timestamp),
                ])),
                patch.object(push.stremio, "addon_collection_set", AsyncMock()) as write,
            ):
                self.assertEqual(await push._push(GRANT, USER, CATALOGS), (expected, None))
                write.assert_not_awaited()

    async def test_cooldown_defers_current_request(self):
        last = datetime.now(UTC) - timedelta(minutes=5)
        collection = MagicMock()
        collection.find_one.return_value = GRANT | {"pushed_at": last.replace(tzinfo=None)}
        with (
            patch.object(push, "grants", return_value=collection),
            patch.object(push, "_push", AsyncMock()) as upstream,
        ):
            await push._run_claimed(GRANT["_id"])
        upstream.assert_not_awaited()
        self.assertEqual(collection.update_one.call_args.args, (
            {"_id": GRANT["_id"], "link_id": "link", "push_request": "request"},
            {"$set": {"push_due_at": last + timedelta(hours=1)}},
        ))

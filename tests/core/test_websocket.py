import tests  # noqa: F401  isort: skip

import asyncio
import unittest
from unittest.mock import AsyncMock

from quart import Quart

from app.lib import mongo_session


class TestWebsocket(unittest.IsolatedAsyncioTestCase):
    async def test_unknown_websocket_is_refused_without_an_error(self):
        app = Quart(__name__)
        app.session_interface = mongo_session.MongoSessionInterface()
        sent = []
        scope = {"type": "websocket", "path": "/wisp/", "raw_path": b"/wisp/", "query_string": b"", "headers": [],
                 "scheme": "ws", "root_path": "", "subprotocols": [], "http_version": "1.1", "asgi": {"version": "3.0"},
                 "extensions": {"websocket.http.response": {}}}
        incoming = [{"type": "websocket.connect"}]

        async def receive():
            return incoming.pop() if incoming else await asyncio.Event().wait()

        await asyncio.wait_for(app(scope, receive, AsyncMock(side_effect=sent.append)), 5)
        self.assertEqual(sent[0]["status"], 404)

"""Run from the repo root: python -m unittest discover -s tests -t .

Some tests clear whole collections, so they never use your .env. They run on a separate test
database, with made-up keys, and any request to the internet fails at once.
Set TEST_MONGO_URI if your test MongoDB is not on localhost.
"""

import os
import sys
import urllib.error
import urllib.request

import dotenv
import httpx

if "config" in sys.modules:
    raise RuntimeError("Run the tests from the repo root: python -m unittest discover -s tests -t .")

database = os.getenv("TEST_MONGO_DB", "anisync_test")
if not database.startswith("anisync_test"):
    raise RuntimeError("TEST_MONGO_DB must start with anisync_test")

dotenv.load_dotenv = lambda *_args, **_kwargs: False
for name in list(os.environ):
    if name.startswith(("ANILIST_", "FLASK_", "JIKAN_", "KITSU_", "MAL_", "NUVIO_", "PROXY_", "SESSION_", "SIMKL_", "TMDB_", "TVDB_")):
        del os.environ[name]
for name in ("ADDON_LEGACY_HOSTS", "ANIMESCHEDULE_TOKEN", "APP_VERSION", "DEEPSEEK_MODEL", "FANART_API_KEY", "PROTOCOL"):
    os.environ.pop(name, None)
os.environ.update({
    "MONGO_URI": os.getenv("TEST_MONGO_URI", "mongodb://localhost:27017"),
    "MONGO_DB": database,
    "SECRET_KEY": "only-for-tests",
    "FLASK_RUN_HOST": "localhost:5000",
    "CUSTOM_JIKAN_URL": "http://jikan.test/v4",
})
for name in ("MAL", "ANILIST", "SIMKL", "SIMKL_V2"):
    os.environ[f"{name}_CLIENT_ID"] = os.environ[f"{name}_CLIENT_SECRET"] = "test"


def _refuse(_transport, request):
    raise httpx.ConnectError("Tests must not use the internet", request=request)


async def _refuse_async(_transport, request):
    raise httpx.ConnectError("Tests must not use the internet", request=request)


def _refuse_urllib(*_args, **_kwargs):
    raise urllib.error.URLError("Tests must not use the internet")


httpx.HTTPTransport.handle_request = _refuse
httpx.AsyncHTTPTransport.handle_async_request = _refuse_async
urllib.request.urlopen = _refuse_urllib

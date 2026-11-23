import logging
from time import monotonic
from urllib.parse import urlsplit

import httpx

from app.lib.log import get_logger
from config import Config

_client: httpx.AsyncClient | None = None
_logger = get_logger("http")
_SERVICE_NAMES = {
    "graphql.anilist.co": "AniList",
    "api.myanimelist.net": "MAL",
    "myanimelist.net": "MAL",
    "kitsu.io": "Kitsu",
    "kitsu.app": "Kitsu",
    "api.simkl.com": "Simkl",
    "api4.thetvdb.com": "TVDB",
    "api.jikan.moe": "Jikan",
    "api.ani.zip": "AniZip",
    "webservice.fanart.tv": "Fanart",
    "api.rpdb.co": "RPDB",
    "api.ratingposterdb.com": "RPDB",
}
_IMAGE_HOSTS = {"media.kitsu.app", "media.kitsu.io", "images.metahub.space", "s4.anilist.co", "cdn.myanimelist.net"}
_IMAGE_EXTENSIONS = (".jpg", ".jpeg", ".png", ".webp", ".gif", ".avif")


def _service_name(host: str) -> str:
    name = _SERVICE_NAMES.get(host)
    if name:
        return name
    try:
        jikan_host = urlsplit(Config.CUSTOM_JIKAN_URL).hostname
    except ValueError:
        jikan_host = None
    return "Jikan" if jikan_host == host else host


class PersistentAsyncClient(httpx.AsyncClient):
    async def send(self, request: httpx.Request, **kwargs) -> httpx.Response:
        # Time the complete send, including redirects and, for non-streamed calls, the body read.
        started = monotonic()
        try:
            response = await super().send(request, **kwargs)
        except httpx.RequestError as error:
            _logger.warning(
                "%s %s → %s in %.0fms",
                _service_name(request.url.host), request.method, type(error).__name__,
                (monotonic() - started) * 1000,
            )
            raise

        elapsed_ms = (monotonic() - started) * 1000
        status = response.status_code
        mode = Config.LOG_HTTP_CALLS
        image = (
            request.url.host in _IMAGE_HOSTS
            or request.url.path.lower().endswith(_IMAGE_EXTENSIONS)
            or response.headers.get("content-type", "").lower().startswith("image/")
        )
        if image and status < 400:
            return response
        if mode == "all" or status >= 500 or (mode == "slow" and (status >= 400 or elapsed_ms > Config.LOG_SLOW_MS)):
            _logger.log(
                logging.INFO if mode == "all" else logging.WARNING,
                "%s %s → %d in %.0fms", _service_name(request.url.host), request.method, status, elapsed_ms,
            )
        return response

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc_val, exc_tb):
        pass

    async def aclose(self):
        pass

    async def _real_close(self):
        try:
            await super().aclose()
            logging.info("Released shared persistent connection pool.")
        except Exception:
            _logger.exception("Failed to cleanly close shared connection pool")


def init_client():
    global _client
    if _client is None:
        mounts = {}
        direct_limits = httpx.Limits(
            max_connections=1000,
            max_keepalive_connections=100,
            keepalive_expiry=30.0,
        )
        proxy_limits = httpx.Limits(
            max_connections=None,
            max_keepalive_connections=0,
            keepalive_expiry=10.0,
        )
        default_timeout = httpx.Timeout(8.0, connect=5.0, pool=2.0)

        # Determine global proxy
        global_proxy = Config.PROXY_URL if Config.PROXY_URL else None

        # Specific proxy overrides
        services = {
            "graphql.anilist.co": Config.PROXY_ANILIST,
            "api.myanimelist.net": Config.PROXY_MAL,
            "myanimelist.net": Config.PROXY_MAL,
            "api.simkl.com": Config.PROXY_SIMKL,
            "api.jikan.moe": Config.PROXY_JIKAN,
            "kitsu.io": Config.PROXY_KITSU,
            "kitsu.app": Config.PROXY_KITSU,
            "api.ani.zip": Config.PROXY_ANIZP,
            "v3-cinemeta.strem.io": Config.PROXY_CINEMETA,
            "arm.haglund.dev": Config.PROXY_ARM,
            "raw.githubusercontent.com": Config.PROXY_GITHUB,
            "images.metahub.space": Config.PROXY_METAHUB,
            "api.rpdb.co": Config.PROXY_RPDB,
            "api.ratingposterdb.com": Config.PROXY_RPDB,
            "webservice.fanart.tv": Config.PROXY_FANART,
            "api4.thetvdb.com": Config.PROXY_TVDB,
        }

        for domain, proxy_val in services.items():
            if proxy_val:
                if proxy_val.lower() in ["direct", "none"]:
                    # Map to direct transport to force direct connection with keepalive
                    mounts[f"all://{domain}"] = httpx.AsyncHTTPTransport(limits=direct_limits)
                else:
                    # Proxy transport: disable keepalive so rotating proxies change IP on every request
                    mounts[f"all://{domain}"] = httpx.AsyncHTTPTransport(proxy=proxy_val, limits=proxy_limits)
            elif global_proxy:
                # Fallback to global proxy explicitly with rotating limits
                mounts[f"all://{domain}"] = httpx.AsyncHTTPTransport(proxy=global_proxy, limits=proxy_limits)

        # General default fallback for all other domains
        if global_proxy:
            mounts["all://"] = httpx.AsyncHTTPTransport(proxy=global_proxy, limits=proxy_limits)

        _client = PersistentAsyncClient(
            timeout=default_timeout,
            limits=direct_limits,
            mounts=mounts,
        )

        if mounts:
            # Format mounts for readable logging
            readable_mounts = {}
            for k, v in mounts.items():
                pool = getattr(v, "_pool", None)
                if pool and getattr(pool, "_proxy_url", None) is not None:
                    readable_mounts[str(k)] = "Proxy"
                else:
                    readable_mounts[str(k)] = "Direct"
            logging.info("Initialized shared persistent connection pool with proxy routing: %s", readable_mounts)
        else:
            logging.info("Initialized shared persistent connection pool (Direct Connection).")


def get_client() -> httpx.AsyncClient:
    global _client
    if _client is None:
        init_client()
    return _client


async def close_client():
    global _client
    if _client is not None:
        await _client._real_close()
        _client = None

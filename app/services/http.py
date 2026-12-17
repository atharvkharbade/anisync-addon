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
    "jikanfortheweebs.midnightignite.me": "Jikan (mirror)",
    "api.tenrai.org": "Jikan (Tenrai)",
    "api.ani.zip": "AniZip",
    "webservice.fanart.tv": "Fanart",
    "api.rpdb.co": "RPDB",
    "api.ratingposterdb.com": "RPDB",
    "api.themoviedb.org": "TMDB",
    "api.malsync.moe": "MALSync",
    "api.strem.io": "Stremio",
    "api.nuvio.tv": "Nuvio",
}
_IMAGE_HOSTS = {"media.kitsu.app", "media.kitsu.io", "images.metahub.space", "s4.anilist.co", "cdn.myanimelist.net"}
_IMAGE_EXTENSIONS = (".jpg", ".jpeg", ".png", ".webp", ".gif", ".avif")


def _url_host(url: str | None) -> str | None:
    if not url:
        return None
    try:
        parsed = urlsplit(str(url).strip())
        return parsed.hostname.lower() if parsed.scheme in ("http", "https") and parsed.hostname else None
    except ValueError:
        return None


def _jikan_public_hosts() -> list[str]:
    raw = getattr(Config, "JIKAN_PUBLIC_URLS", ())
    urls = [part.strip() for part in raw.split(",")] if isinstance(raw, str) else list(raw or ())
    hosts: list[str] = []
    for url in urls:
        host = _url_host(url)
        if host and host not in hosts:
            hosts.append(host)
    return hosts


def _service_name(host: str) -> str:
    norm_host = (host or "").lower()
    if norm_host and norm_host == _url_host(getattr(Config, "CUSTOM_JIKAN_URL", "")):
        return "Jikan (self-hosted)"
    for url_attr, label in (
        ("NUVIO_BASE_URL", "Nuvio"),
        ("ANILIST_API_URL", "AniList"),
        ("MAL_API_URL", "MAL"),
        ("SIMKL_API_URL", "Simkl"),
        ("KITSU_API_BASE", "Kitsu"),
    ):
        if norm_host and norm_host == _url_host(getattr(Config, url_attr, "")):
            return label
    name = _SERVICE_NAMES.get(norm_host)
    if name:
        return name
    if norm_host in _jikan_public_hosts():
        return "Jikan (mirror)"
    return host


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
            _logger.info("Released shared persistent connection pool.")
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

        # Specific proxy overrides (derive dynamic hosts from configured base URLs).
        services = {
            "graphql.anilist.co": Config.PROXY_ANILIST,
            "api.myanimelist.net": Config.PROXY_MAL,
            "myanimelist.net": Config.PROXY_MAL,
            "api.simkl.com": Config.PROXY_SIMKL,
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
            "api.themoviedb.org": getattr(Config, "PROXY_TMDB", ""),
            "api.malsync.moe": getattr(Config, "PROXY_MALSYNC", ""),
            "api.strem.io": getattr(Config, "PROXY_STREMIO", ""),
            _url_host(getattr(Config, "NUVIO_BASE_URL", "")) or "api.nuvio.tv": getattr(Config, "PROXY_NUVIO", ""),
        }
        for url_attr, proxy_val in (
            ("ANILIST_API_URL", Config.PROXY_ANILIST),
            ("MAL_API_URL", Config.PROXY_MAL),
            ("SIMKL_API_URL", Config.PROXY_SIMKL),
            ("KITSU_API_BASE", Config.PROXY_KITSU),
        ):
            host = _url_host(getattr(Config, url_attr, ""))
            if host:
                services.setdefault(host, proxy_val)
        for jikan_host in _jikan_public_hosts():
            services[jikan_host] = Config.PROXY_JIKAN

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

        # Self-hosted Jikan stays direct even if PROXY_URL is set or host repeats in JIKAN_PUBLIC_URLS.
        custom_jikan_host = _url_host(getattr(Config, "CUSTOM_JIKAN_URL", ""))
        if custom_jikan_host:
            custom_proxy = (getattr(Config, "PROXY_JIKAN_CUSTOM", "") or "").strip()
            if custom_proxy and custom_proxy.lower() not in ("direct", "none"):
                mounts[f"all://{custom_jikan_host}"] = httpx.AsyncHTTPTransport(proxy=custom_proxy, limits=proxy_limits)
            else:
                mounts[f"all://{custom_jikan_host}"] = httpx.AsyncHTTPTransport(limits=direct_limits)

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
            _logger.info("Initialized shared persistent connection pool with proxy routing: %s", readable_mounts)
        else:
            _logger.info("Initialized shared persistent connection pool (Direct Connection).")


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

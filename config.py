import os
from datetime import date, timedelta

from dotenv import load_dotenv

load_dotenv()


def _env_choice(name: str, default: str, choices: tuple[str, ...]) -> str:
    value = os.getenv(name, default).strip().lower()
    return value if value in choices else default


def _env_nonnegative_int(name: str, default: int | None = None) -> int | None:
    try:
        value = int(os.getenv(name, ""))
    except ValueError:
        return default
    return value if value >= 0 else default


def _env_date(name: str) -> date | None:
    value = os.getenv(name, "").strip()
    return date.fromisoformat(value) if value else None


class Config:
    APP_VERSION = os.getenv("APP_VERSION", "2.0.11")
    JSON_SORT_KEYS = False
    FLASK_HOST = os.getenv("FLASK_RUN_HOST", "localhost")
    FLASK_PORT = os.getenv("FLASK_RUN_PORT", "5000")
    ADDON_LEGACY_HOSTS = tuple(filter(None, (host.strip() for host in os.getenv("ADDON_LEGACY_HOSTS", "").split(","))))
    LEGACY_UID_CUTOFF = _env_date("LEGACY_UID_CUTOFF")
    NUVIO_BASE_URL = os.getenv("NUVIO_BASE_URL", "https://api.nuvio.tv").rstrip("/")
    NUVIO_PUBLISHABLE_KEY = os.getenv(
        "NUVIO_PUBLISHABLE_KEY",
        "sb_publishable_1Clq8rlTVACkdcZuqr6_AD__xUUC_EN" if NUVIO_BASE_URL == "https://api.nuvio.tv" else "",
    ).strip()
    NUVIO_WATCHED_SYNC_ENABLED = _env_choice("NUVIO_WATCHED_SYNC_ENABLED", "true", ("true", "false")) == "true"
    DEBUG = os.getenv("FLASK_DEBUG", "False").lower() in ["1", "true"]

    LOG_LEVEL = _env_choice(
        "LOG_LEVEL", "info", ("debug", "info", "warning", "warn", "error", "critical", "fatal", "notset")
    ).upper()
    LOG_FORMAT = _env_choice("LOG_FORMAT", "text", ("text", "json"))
    LOG_HTTP_CALLS = _env_choice("LOG_HTTP_CALLS", "slow", ("off", "slow", "all"))
    LOG_SLOW_MS = _env_nonnegative_int("LOG_SLOW_MS", 1500)
    LOG_ACCESS = _env_choice("LOG_ACCESS", "on", ("off", "on"))
    LOG_RETENTION_DAYS = _env_nonnegative_int("LOG_RETENTION_DAYS")

    SECRET_KEY = os.getenv("SECRET_KEY")
    if not SECRET_KEY:
        if not DEBUG:
            raise ValueError("SECRET_KEY environment variable is required in production!")
        SECRET_KEY = "change-me-in-production"

    SESSION_TYPE = os.getenv("SESSION_TYPE", "filesystem")
    SESSION_COOKIE_SAMESITE = os.getenv("SESSION_COOKIE_SAMESITE", "Lax")
    SESSION_COOKIE_SECURE = os.getenv("SESSION_COOKIE_SECURE", "False").lower() in ["1", "true"] or (not DEBUG and os.getenv("PROTOCOL", "https").lower() == "https")
    SEND_FILE_MAX_AGE_DEFAULT = timedelta(days=7)
    PERMANENT_SESSION_LIFETIME = timedelta(days=30)

    # MongoDB
    MONGO_URI = os.getenv("MONGO_URI", "mongodb://localhost:27017")
    MONGO_DB = os.getenv("MONGO_DB", "anisync")

    # Proxy Support
    PROXY_URL = os.getenv("PROXY_URL", "")
    # When a proxy can't be reached, resend the request from the server IP (set false to never go direct).
    PROXY_DIRECT_FALLBACK = os.getenv("PROXY_DIRECT_FALLBACK", "true").strip().lower() not in ("0", "false", "no", "off")
    PROXY_ANILIST = os.getenv("PROXY_ANILIST", "")
    PROXY_MAL = os.getenv("PROXY_MAL", "")
    PROXY_SIMKL = os.getenv("PROXY_SIMKL", "")
    PROXY_JIKAN = os.getenv("PROXY_JIKAN", "")
    PROXY_JIKAN_CUSTOM = os.getenv("PROXY_JIKAN_CUSTOM", "")
    PROXY_KITSU = os.getenv("PROXY_KITSU", "")
    PROXY_ANIZP = os.getenv("PROXY_ANIZP", "")
    PROXY_CINEMETA = os.getenv("PROXY_CINEMETA", "")
    PROXY_ARM = os.getenv("PROXY_ARM", "")
    PROXY_GITHUB = os.getenv("PROXY_GITHUB", "")
    PROXY_METAHUB = os.getenv("PROXY_METAHUB", "")
    PROXY_RPDB = os.getenv("PROXY_RPDB", "")
    PROXY_FANART = os.getenv("PROXY_FANART", "")
    PROXY_TMDB = os.getenv("PROXY_TMDB", "")
    PROXY_MALSYNC = os.getenv("PROXY_MALSYNC", "")
    PROXY_STREMIO = os.getenv("PROXY_STREMIO", "")
    PROXY_NUVIO = os.getenv("PROXY_NUVIO", "")
    FANART_API_KEY = os.getenv("FANART_API_KEY", "")
    TMDB_API_KEY = os.getenv("TMDB_API_KEY", "").strip()
    ANIMESCHEDULE_TOKEN = os.getenv("ANIMESCHEDULE_TOKEN", "").strip()
    TMDB_READ_TOKEN = os.getenv("TMDB_READ_TOKEN", "").strip()
    # TMDB's official alternate API host; some networks reset connections to api.themoviedb.org.
    TMDB_API_BASE = (os.getenv("TMDB_API_BASE", "").strip() or "https://api.tmdb.org/3").rstrip("/")
    PROXY_TVDB = os.getenv("PROXY_TVDB", "")
    TVDB_API_KEY = os.getenv("TVDB_API_KEY", "")
    # DeepSeek model used for AI recommendations (overridable without a code change).
    # "deepseek-chat" is a retired alias; requests are sent with thinking disabled.
    DEEPSEEK_MODEL = os.getenv("DEEPSEEK_MODEL", "deepseek-flash")

    # MAL OAuth
    MAL_CLIENT_ID = os.getenv("MAL_CLIENT_ID", "")
    MAL_CLIENT_SECRET = os.getenv("MAL_CLIENT_SECRET", "")

    # AniList OAuth (authorization code flow)
    ANILIST_CLIENT_ID = os.getenv("ANILIST_CLIENT_ID", "")
    ANILIST_CLIENT_SECRET = os.getenv("ANILIST_CLIENT_SECRET", "")

    # Simkl OAuth
    SIMKL_CLIENT_ID = os.getenv("SIMKL_CLIENT_ID", "")
    SIMKL_CLIENT_SECRET = os.getenv("SIMKL_CLIENT_SECRET", "")
    SIMKL_V2_CLIENT_ID = os.getenv("SIMKL_V2_CLIENT_ID", "").strip()
    SIMKL_V2_CLIENT_SECRET = os.getenv("SIMKL_V2_CLIENT_SECRET", "").strip()
    SIMKL_AUTH_V2_ENABLED = (
        os.getenv("SIMKL_AUTH_V2_ENABLED", "").strip().lower() in ("1", "true")
        and bool(SIMKL_V2_CLIENT_ID and SIMKL_V2_CLIENT_SECRET)
    )

    # Kitsu Authentication
    KITSU_API_BASE = os.getenv("KITSU_API_BASE", "https://kitsu.io/api/edge").rstrip("/")
    KITSU_OAUTH_URL = os.getenv("KITSU_OAUTH_URL", "https://kitsu.io/api/oauth/token")
    KITSU_USERNAME = os.getenv("KITSU_USERNAME", "")
    KITSU_PASSWORD = os.getenv("KITSU_PASSWORD", "")
    KITSU_CLIENT_ID = os.getenv(
        "KITSU_CLIENT_ID",
        "dd031b32d2f56c990b1425efe6c42ad847e7fe3ab46bf1299f05ecd856bdb7dd",
    )
    KITSU_CLIENT_SECRET = os.getenv(
        "KITSU_CLIENT_SECRET",
        "54d7307928f63414defd96399fc31ba847961ceaecef3a5fd93144e960c0e151",
    )

    # API endpoints (Allows routing through Cloudflare Workers or proxies)
    CUSTOM_JIKAN_URL = os.getenv("CUSTOM_JIKAN_URL", os.getenv("JIKAN_API_URL", "")).strip()
    JIKAN_PUBLIC_URLS = tuple(part.strip() for part in os.getenv("JIKAN_PUBLIC_URLS", "").split(",") if part.strip())
    ANILIST_REC_ATTEMPTS_PER_MINUTE = max(1, _env_nonnegative_int("ANILIST_REC_ATTEMPTS_PER_MINUTE", 20))
    ANILIST_API_URL = os.getenv("ANILIST_API_URL", "https://graphql.anilist.co")
    MAL_API_URL = os.getenv("MAL_API_URL", "https://api.myanimelist.net/v2")
    SIMKL_API_URL = os.getenv("SIMKL_API_URL", "https://api.simkl.com")

    if DEBUG:
        PROTOCOL = "http"
        REDIRECT_URL = f"{FLASK_HOST}:{FLASK_PORT}"
    else:
        PROTOCOL = "https"
        REDIRECT_URL = f"{FLASK_HOST}"


KITSU_ID_PREFIX = "kitsu:"


def kitsu_login_enabled() -> bool:
    """Returns True only when both Kitsu username and password are set."""
    return bool(Config.KITSU_USERNAME and Config.KITSU_PASSWORD)


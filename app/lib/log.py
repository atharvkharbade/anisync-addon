import json
import logging
import re
from contextvars import ContextVar
from datetime import UTC, datetime

from config import Config

correlation_id_var: ContextVar[str | None] = ContextVar("correlation_id", default=None)
user_id_var: ContextVar[str | None] = ContextVar("user_id", default=None)

# Match both plain text and the escaped form of quoted values in JSON logs.
_SECRET_FIELD = (
    r"(?:\b|(?<=%22)|(?<=%27)|(?<=%3f)|(?<=%26))"
    r"(?:(?:[a-z0-9_-]*_)?(?:access_token|refresh_token|client_secret|api[-_]?key|password|manifest_token|auth_?key|pin|code_verifier)|[a-z0-9_-]+_token|top_poster_key|fanart_personal_key|replaced_simkl_refresh)"
    r'(?:\\?"|\x27|%22|%27)?\s*(?:=|:|%3d|%3a)\s*'
)
_SECRET_VALUE = (
    r'(?:\\"(?:\\\\(?:\\"|\\\\|[^"\\])|\\[^"\\]|[^"\\])*\\"'
    r'|"(?:\\[\s\S]|[^"\\])*"'
    r"|'(?:\\\\'|\\[\s\S]|[^'\\])*'"
    r'|[^\s&<>"\x27,;\]}\\]+)'
)
_USER_ROUTE = re.compile(
    r"(?P<slash>/|%2f)(?P<id>[a-zA-Z0-9_-]{3,64})"
    r"(?=(?:/|%2f)(?:catalog|custom-catalog|meta|subtitles|configure|poster|background|player|library|manifest\.json)"
    r"(?:/|%2f|[?\s\"'&#\\]|$))",
    re.IGNORECASE,
)
_EVENT_RESOURCE = re.compile(r"^/[^/]+/(player|library)(?:/|$)", re.IGNORECASE)
_EVENT_PATH = re.compile(
    r"""(?:/|%2f)[a-zA-Z0-9_-]{3,64}(?:/|%2f)(player|library)(?=/|%2f|[?\s"'\\]|$)[^\s"'<>\\]*""",
    re.IGNORECASE,
)


def playback_event_resource(path: str) -> str | None:
    match = _EVENT_RESOURCE.match(path)
    return match[1].lower() if match else None


_LABELED_USER_ID = re.compile(r"(?i)(?:\d{3,}|(?:al_|simkl_|guest_)[a-z0-9_-]+|[a-z0-9_-]{16,64})")


def _user_prefix(match: re.Match) -> str:
    value = match["id"]
    return value[:4] + "…" if len(value) > 4 else "…"


def _redact_labeled_user(match: re.Match) -> str:
    marker = match[1]
    user_id = match["id"]
    if marker.endswith("=") or user_id == user_id_var.get() or _LABELED_USER_ID.fullmatch(user_id):
        return marker + _user_prefix(match)
    return match[0]


_REDACTION_RULES = (
    ("Playback event paths", _EVENT_PATH, lambda match: "/" + match[1].lower()),
    (
        "Bearer tokens",
        re.compile(r"(?i)(\bBearer(?:[ \t]+|%20|\+))[^\s&<>\"',;\]}\\]+"),
        r"\1[redacted]",
    ),
    (
        "Token, secret, API key, password and manifest token fields",
        re.compile(rf"(?i)({_SECRET_FIELD}){_SECRET_VALUE}"),
        r"\1[redacted]",
    ),
    (
        "API keys in query strings",
        re.compile(rf"(?i)((?:[?&]|%3f|%26)key(?:=|%3d)){_SECRET_VALUE}"),
        r"\1[redacted]",
    ),
    (
        "OAuth authorization codes in query strings and JSON",
        re.compile(rf'(?i)((?:[?&]|%3f|%26)code(?:=|%3d)|\\?"code\\?"\s*:\s*|%22code%22\s*%3a\s*){_SECRET_VALUE}'),
        r"\1[redacted]",
    ),
    (
        "Poster provider keys in URL paths",
        re.compile(
            r"(?i)((?:\b|(?<=%2f))(?:api\.ratingposterdb\.com|api\.rpdb\.co|top-posters\.com|topposters\.com)"
            r"(?:/|%2f))(?:(?!%2f)[^/\s?\"'\\])+(?=/|%2f)"
        ),
        r"\1[redacted]",
    ),
    (
        "Credentials in proxy URLs",
        re.compile(r"(?i)(\b[a-z][a-z0-9+.-]*://)[^\s/:@\"'\\]+:[^\s/@\"'\\]*@"),
        r"\1[redacted]@",
    ),
    (
        "URL-encoded credentials in proxy URLs",
        re.compile(
            r"(?i)(\b[a-z][a-z0-9+.-]*%3a%2f%2f)(?:(?!%3a|%2f|%40)[^\s&/?\"'\\])+%3a"
            r"(?:(?!%2f|%40)[^\s&/?\"'\\])*(%40)"
        ),
        r"\1[redacted]\2",
    ),
    (
        "User identifiers in addon paths",
        _USER_ROUTE,
        lambda match: match["slash"] + _user_prefix(match),
    ),
    (
        "User identifiers in labeled log messages",
        re.compile(
            r"(?i)(\b(?:user_id=|uid=|for user |unknown user |canonical ))(?P<id>[a-z0-9_-]{3,64})"
            r"(?=[\s:.,)\"'\\]|$)"
        ),
        _redact_labeled_user,
    ),
)


def redact(value: str) -> str:
    for _, pattern, replacement in _REDACTION_RULES:
        value = pattern.sub(replacement, value)
    return value


def user_id_from_path(path: str) -> str | None:
    match = _USER_ROUTE.match(path)
    return match["id"] if match else None


def get_logger(area: str) -> logging.Logger:
    return logging.getLogger(f"anisync.{area}")


class TextFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        if record.name in ("root", "anisync"):
            area = "APP"
        elif record.name.startswith("anisync."):
            area = record.name.split(".", 1)[1].upper()
        else:
            area = record.name.split(".", 1)[0].upper()

        prefix = f"{self.formatTime(record, '%H:%M:%S')} {record.levelname} {area}"
        correlation_id = correlation_id_var.get()
        user_id = user_id_var.get()
        if correlation_id:
            prefix += f"  r:{correlation_id[:6]}"
        if user_id:
            prefix += f" u:{user_id[:4]}" if len(user_id) > 4 else " u:…"
        return redact(f"{prefix}  {super().format(record)}")


class JsonFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        log_record = {
            "timestamp": datetime.fromtimestamp(record.created, UTC).replace(tzinfo=None).isoformat() + "Z",
            "level": record.levelname,
            "message": record.getMessage(),
            "logger": record.name,
            "module": record.module,
            "function": record.funcName,
            "line": record.lineno,
        }
        correlation_id = correlation_id_var.get()
        if correlation_id:
            log_record["correlation_id"] = correlation_id[:6]
        if record.exc_info:
            log_record["exception"] = self.formatException(record.exc_info)
        return redact(json.dumps(log_record))


def _effective_format() -> str:
    return "text" if Config.DEBUG else Config.LOG_FORMAT


def _make_formatter() -> logging.Formatter:
    return JsonFormatter() if _effective_format() == "json" else TextFormatter()


def setup_logging() -> None:
    root = logging.getLogger()
    root.setLevel(Config.LOG_LEVEL)
    # PyMongo command debugging can contain complete documents, including OAuth grants.
    logging.getLogger("pymongo.command").setLevel(logging.WARNING)
    handler = logging.StreamHandler()
    handler.setFormatter(_make_formatter())
    root.handlers[:] = [handler]
    for name in ("uvicorn", "uvicorn.error"):
        logger = logging.getLogger(name)
        logger.handlers[:] = [handler]
        logger.setLevel(Config.LOG_LEVEL)
        logger.propagate = False
    access = logging.getLogger("uvicorn.access")
    access.handlers.clear()
    access.propagate = False
    access.disabled = True


_USER_DATA = (
    "Tracker account names, identifiers and tokens (encrypted)",
    "Preferences, catalog config and an addon installation token",
    "Cached watchlists, anime status and recommendations",
    "The latest sync attempt and success for each tracker",
    "API keys (encrypted) you enter for RPDB, TOP Posters, Fanart, MDBList, Gemini or DeepSeek",
    "If you connect Kitsu, AniSync stores the access and refresh tokens Kitsu returns (encrypted), your Kitsu user ID and "
    "username. Your Kitsu password is sent to Kitsu to sign in and is never stored.",
    "Browser sessions and short-lived records that prevent duplicate subtitle syncs",
    "For users who opt in, per-video playback positions and durations kept for about 24 hours after the "
    "latest update. Pending playback and subtitle jobs expire after up to two days, or one day after processing. "
    "Episode records that prevent duplicate watched updates are kept about 12 hours. When Simkl is connected "
    "and progress sync is enabled, AniSync sends title, episode and playback progress to Simkl.",
    "If you connect Stremio, AniSync stores the profile auth key (encrypted), account and profile IDs, profile name, "
    "a masked email hint and catalog update status. If you sign in with email and password, AniSync also "
    "stores both, encrypted, so it can renew the connection; a profile PIN is stored "
    "encrypted too. It uses the key to read the profile library and, "
    "when row name updates are enabled, changes only its own installed catalog list.",
    "If you connect Nuvio, AniSync stores the refresh token (encrypted), session and account IDs, profile ID and index, "
    "profile name and a masked email hint. Your Nuvio password goes directly to Nuvio. AniSync uses the session "
    "to read that profile's watched items and progress and to add AniSync when you request installation.",
    "Normalized anime history from Stremio and Nuvio expires after six hours. "
    "Disconnect removes the stored grant, history cache and recommendations derived from that connection. "
    "A Stremio profile-selection attempt may retain its temporary auth key, encrypted, for up to five minutes.",
    "If you turn on Continue Watching sync, AniSync copies the resume point of unfinished episodes between your "
    "linked Stremio and Nuvio profiles, and keeps pending copy jobs only until they are done.",
    "Tracker compare only reads your lists; it never changes them. The comparison is cached for 10 minutes, or removed sooner "
    "when you disconnect the tracker or delete your account.",
    "If you turn on watched marks, AniSync adds watched marks to your Stremio library / Nuvio profile from your "
    "trackers. It doesn't remove marks, but if you change the same title in Stremio at the same moment, one of "
    "the two changes can be lost. AniSync stores per-title sync progress and pending updates for the linked "
    "profile until you disconnect, relink, or delete your account.",
)
_DELETE_DATA = (
    "“Delete my data” on the configure page removes your user record, associated sessions, "
    "watchlist, anime status and recommendation caches, subtitle sync debounce records, playback event records, "
    "and any Stremio or Nuvio grants, history caches, and watched sync progress."
)
_POLICY_NOTE = "This page shows how this instance is configured. Self-hosted instances can change the code."


def describe_logging_policy() -> dict:
    formatter = _make_formatter()
    correlation = correlation_id_var.set("3fa9c1")
    user = user_id_var.set("7d2eExample")
    try:
        examples = {}
        for area, message in (
            ("sync", 'Synced "Example Anime" ep 5 → AniList, MAL (Simkl skipped: not connected)'),
            ("http", "GET /7d2eExample/catalog/anime/anisync_rec.json → 200 in 184ms"),
        ):
            record = logging.LogRecord(f"anisync.{area}", logging.INFO, "", 0, message, (), None)
            record.created = datetime(2026, 1, 1, 12, 4, 31, tzinfo=UTC).timestamp()
            examples["request" if area == "http" else area] = formatter.format(record)
    finally:
        user_id_var.reset(user)
        correlation_id_var.reset(correlation)
    return {
        "log_level": logging.getLevelName(logging.getLevelNamesMapping()[Config.LOG_LEVEL]),
        "log_format": _effective_format(),
        "log_access": Config.LOG_ACCESS,
        "log_http_calls": Config.LOG_HTTP_CALLS,
        "log_slow_ms": Config.LOG_SLOW_MS,
        "redaction": [name for name, _, _ in _REDACTION_RULES],
        "examples": examples,
        "retention_days": Config.LOG_RETENTION_DAYS,
        "retention_note": "Not stated by this host" if Config.LOG_RETENTION_DAYS is None else "Stated by the host",
        "user_data": _USER_DATA,
        "deletion": _DELETE_DATA,
        "note": _POLICY_NOTE,
    }

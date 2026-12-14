import asyncio
from dataclasses import dataclass
from urllib.parse import unquote_to_bytes

from pymongo import timeout
from quart import Blueprint, g, request

from app.lib.log import get_logger
from app.routes.install_access import resolve_install
from app.routes.utils import get_remote_ip, is_valid_user_id, respond_with
from app.services.db.events import active_user, clear_user_events
from app.services.playback_events import accept_library, accept_player, schedule_event_work
from app.services.progress_sync import ParsedId, parse_stremio_id

events_bp = Blueprint("events", __name__)
_logger = get_logger("sync")
_MAX_MS = 48 * 60 * 60 * 1000
_WINDOW = 60


@dataclass(frozen=True)
class Event:
    credential: str
    resource: str
    content_type: str
    parsed: ParsedId
    action: str
    position: int = 0
    duration: int = 0
    videos: tuple[ParsedId, ...] = ()


def _decode(raw: bytes) -> str:
    return unquote_to_bytes(raw).decode("utf-8")


def _parse_ms(value: str) -> int:
    if not (0 < len(value) <= 9 and value.isascii() and value.isdecimal()):
        raise ValueError
    number = int(value)
    if number > _MAX_MS:
        raise ValueError
    return number


def parse_event_path(raw_path: bytes) -> Event | None:
    if not raw_path or len(raw_path) > 4096 or not raw_path.endswith(b".json"):
        return None
    try:
        leading, credential, resource, content_type, media, raw_extra = raw_path[:-5].split(b"/")
        credential, resource, content_type = map(_decode, (credential, resource, content_type))
        if leading or credential != credential.strip() or not is_valid_user_id(credential) or content_type not in ("anime", "series", "movie"):
            return None
        parsed = parse_stremio_id(_decode(media), strict=True)
        if parsed is None:
            return None
        extra = {}
        extra_keys = ("action", "currentTime", "duration") if resource == "player" else ("action", "videoId")
        for pair in raw_extra.split(b"&"):
            key, sep, value = pair.partition(b"=")
            key = _decode(key)
            if key in extra_keys:
                if not sep or key in extra:
                    return None
                extra[key] = _decode(value)
        action = extra["action"]

        if resource == "player" and action in ("start", "pause", "stop"):
            return Event(
                credential, resource, content_type, parsed, action,
                _parse_ms(extra["currentTime"]), _parse_ms(extra["duration"]),
            )
        if resource != "library" or action not in ("libraryAdd", "libraryRemove", "watched", "unwatched"):
            return None
        if parsed.season is not None or parsed.episode != 1:
            return None
        videos = ()
        if action == "watched" and "videoId" in extra:
            entries = extra["videoId"].split(",")
            if len(entries) > 100:
                return None
            videos = tuple(parse_stremio_id(value, strict=True) for value in entries)
            if any(video is None or (video.source, video.id) != (parsed.source, parsed.id) for video in videos):
                return None
        return Event(credential, resource, content_type, parsed, action, videos=videos)
    except (KeyError, ValueError):
        return None


# The clock bucket and its size are process-local. User-independent bounds also
# keep random credentials from accumulating unbounded buckets within the window.
_buckets = {True: {}, False: {}}
_last_bucket = -1


def _allow_event(event: Event) -> bool:
    global _last_bucket
    window = int(asyncio.get_running_loop().time() // _WINDOW)
    if window != _last_bucket:
        for bucket in _buckets.values():
            bucket.clear()
        _last_bucket = window
    transient = event.action in ("start", "pause")
    bucket = _buckets[transient]
    key = (get_remote_ip(), event.credential)
    if key not in bucket and len(bucket) >= 10000:
        return False
    count = bucket.get(key, 0)
    if count >= (240 if transient else 60):
        return False
    bucket[key] = count + 1
    return True


async def acknowledge_event(status=200):
    response = await respond_with({"success": True})
    response.headers["Cache-Control"] = "no-store"
    response.status_code = status
    return response


def _accept(event):
    with timeout(5):
        access = resolve_install(event.credential)
        if not access or access.notice_only:
            return [], None
        from app.services.db.events import tracking_events_enabled

        user = access.user
        if not tracking_events_enabled(user):
            return [], None
        if event.resource == "player":
            job_ids, mirror = accept_player(user, event.content_type, event.parsed, event.action, event.position, event.duration)
        else:
            job_ids = [accept_library(user, event.content_type, event.parsed, event.videos)]
            mirror = None
        uid, consent = str(user["uid"]), user.get("tracking_events_revision")
        if not active_user(uid, consent):
            clear_user_events(uid, consent)
            return [], None
        return job_ids, mirror


@events_bp.route("/<user_id>/player", defaults={"rest": ""}, strict_slashes=False, endpoint="player")
@events_bp.route("/<user_id>/player/<path:rest>", endpoint="player")
@events_bp.route("/<user_id>/library", defaults={"rest": ""}, strict_slashes=False, endpoint="library")
@events_bp.route("/<user_id>/library/<path:rest>", endpoint="library")
async def handle_event(user_id, rest):
    if request.method != "GET":
        return await acknowledge_event()
    event = parse_event_path(request.scope.get("raw_path", b""))
    if event is None:
        return await acknowledge_event()
    g.event_action = event.action
    if not _allow_event(event):
        return await acknowledge_event(429)
    if event.resource == "library" and event.action != "watched":
        _logger.debug("Ignoring library event %s", event.action)
        return await acknowledge_event()

    try:
        job_ids, mirror = await asyncio.to_thread(_accept, event)
    except Exception as error:
        _logger.warning("Could not persist playback event: %s", type(error).__name__)
        return await acknowledge_event(503)
    try:
        schedule_event_work(job_ids, mirror, event.action)
    except Exception as error:
        _logger.warning("Could not schedule playback event: %s", type(error).__name__)
    return await acknowledge_event()

import asyncio
from dataclasses import asdict

from quart import Blueprint

from app.lib.log import get_logger
from app.routes.install_access import resolve_install
from app.routes.utils import is_valid_user_id, rate_limit, respond_with
from app.services.db.events import enqueue_fallback, utc_now
from app.services.db.scrobble_debounce import claim_scrobble, release_scrobble
from app.services.playback_events import video_key
from app.services.progress_sync import (
    TRACKER_TOKENS,
    clean_content_id,
    parse_stremio_id,
    progress_sync_enabled,
    resolve_ids,
    sync_episode,
)

logger = get_logger("sync")


subtitles_bp = Blueprint("subtitles", __name__)


@subtitles_bp.route("/<user_id>/subtitles/<string:content_type>/<path:content_id>.json")
@rate_limit(limit=60, period_seconds=60)
async def handle_subtitles(user_id: str, content_type: str, content_id: str):
    empty = {"subtitles": []}
    if not is_valid_user_id(user_id):
        return await respond_with(empty)

    parsed = parse_stremio_id(content_id)
    if parsed is None:
        return await respond_with(empty)

    access = resolve_install(user_id)
    if not access:
        logger.warning("Unknown user")
        return await respond_with(empty)

    if access.notice_only:
        return await respond_with(empty)

    user = access.user
    if user.get("tracking_events_enabled") is True:
        if content_type in ("anime", "series", "movie") and any(
            progress_sync_enabled(user, tracker) for tracker in TRACKER_TOKENS
        ):
            try:
                await asyncio.to_thread(
                    enqueue_fallback, str(user["uid"]), video_key(parsed), user.get("tracking_events_revision"),
                    asdict(parsed), content_type, utc_now(),
                )
            except Exception as error:
                logger.warning("Could not queue subtitle fallback: %s", type(error).__name__)
        return await respond_with(empty)

    key = (str(user["uid"]), clean_content_id(content_id), parsed.episode)
    owner = claim_scrobble(*key)
    if owner is None:
        logger.debug("Debouncing duplicate subtitle scrobble")
        return await respond_with(empty)

    if not any(progress_sync_enabled(user, tracker) for tracker in TRACKER_TOKENS):
        release_scrobble(*key, owner)
        return await respond_with(empty)

    ids = await resolve_ids(parsed)
    exact = parse_stremio_id(clean_content_id(content_id), strict=True)
    watched_numbering = exact == parsed and parsed.source == "kitsu" and parsed.season is None
    await sync_episode(
        user, ids, parsed.episode, content_type=content_type, season=parsed.season,
        watched_numbering=watched_numbering,
    )
    return await respond_with(empty)

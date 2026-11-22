import logging

from quart import Blueprint

from app.routes.utils import is_valid_user_id, rate_limit, respond_with
from app.services.db import get_user
from app.services.db.scrobble_debounce import claim_scrobble, release_scrobble
from app.services.progress_sync import (
    TRACKER_TOKENS,
    clean_content_id,
    parse_stremio_id,
    progress_sync_enabled,
    resolve_ids,
    sync_episode,
)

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

    user = get_user(user_id, for_manifest=True)
    if not user:
        logging.warning("Unknown user_id=%s", user_id)
        return await respond_with(empty)

    key = (str(user["uid"]), clean_content_id(content_id), parsed.episode)
    owner = claim_scrobble(*key)
    if owner is None:
        logging.debug("Debouncing duplicate subtitle scrobble")
        return await respond_with(empty)

    if not any(progress_sync_enabled(user, tracker) for tracker in TRACKER_TOKENS):
        release_scrobble(*key, owner)
        return await respond_with(empty)

    ids = await resolve_ids(parsed)
    await sync_episode(
        user, ids, parsed.episode, content_type=content_type, season=parsed.season, cache_user_id=user_id
    )
    return await respond_with(empty)

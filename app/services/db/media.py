from datetime import UTC, datetime, timedelta

from app.lib.anilist_covers import hd_cover_url
from app.lib.log import get_logger

from .connection import db, jikan_cache_collection

# ── Jikan episode filler cache ────────────────────────────────────────────────

logger = get_logger("catalog")


JIKAN_CACHE_TTL_HOURS = 168


def get_jikan_episode_flags(mal_id: str, episode: int) -> dict[str, bool | None] | None:
    """Return fresh episode flags; older entries may lack a recap flag."""
    try:
        doc = jikan_cache_collection.find_one({"mal_id": str(mal_id), "episode": int(episode)})
        if doc:
            cached_at = doc.get("cached_at", datetime.min)
            # Ensure naive UTC for age comparison if doc was stored naive
            if hasattr(cached_at, "tzinfo") and cached_at.tzinfo is not None:
                now = datetime.now(UTC)
            else:
                now = datetime.now(UTC).replace(tzinfo=None)
            age = now - cached_at
            if age < timedelta(hours=JIKAN_CACHE_TTL_HOURS):
                return {"filler": bool(doc["filler"]), "recap": doc.get("recap")}
    except Exception as e:
        logger.error("Jikan cache read error: %s", type(e).__name__)
    return None


def get_jikan_filler_cache(mal_id: str, episode: int) -> bool | None:
    flags = get_jikan_episode_flags(mal_id, episode)
    return flags["filler"] if flags is not None else None


def set_jikan_filler_cache(mal_id: str, episode: int, filler: bool):
    set_jikan_episode_flags(mal_id, episode, filler)


def set_jikan_episode_flags(mal_id: str, episode: int, filler: bool | None, recap: bool | None = None):
    fields = {"cached_at": datetime.now(UTC).replace(tzinfo=None)}
    if recap is not None:
        fields["recap"] = recap
    update = {"$set": fields}
    if filler is None:
        update["$setOnInsert"] = {"filler": False}
    else:
        fields["filler"] = filler
    try:
        jikan_cache_collection.update_one(
            {"mal_id": str(mal_id), "episode": int(episode)},
            update,
            upsert=True,
        )
    except Exception as e:
        logger.error("Jikan cache write error: %s", type(e).__name__)


# ── AniList media cache ───────────────────────────────────────────────────────


def get_cached_anilist_media(anilist_id: int) -> dict | None:
    """Retrieve cached AniList media metadata and dynamically update timeUntilAiring."""
    try:
        col = db.get_collection("anilist_meta_cache")
        now = datetime.now(UTC)
        doc = col.find_one({"anilist_id": anilist_id, "expires_at": {"$gt": now}})
        if not doc:
            return None

        media_data = doc.get("data")
        if not media_data or not isinstance(media_data, dict):
            return None

        # Dynamically recalculate timeUntilAiring for live accuracy
        next_ep = media_data.get("nextAiringEpisode")
        if next_ep and isinstance(next_ep, dict) and next_ep.get("airingAt"):
            airing_at = next_ep["airingAt"]
            current_epoch = int(now.timestamp())
            if current_epoch >= airing_at:
                # Episode already aired, consider cache stale so fresh data is fetched
                return None
            next_ep["timeUntilAiring"] = max(0, airing_at - current_epoch)

        return media_data
    except Exception as e:
        logger.error("Failed to read from anilist_meta_cache for anilist_id=%s: %s", anilist_id, type(e).__name__)
        return None


def cache_anilist_media(anilist_id: int, media_data: dict) -> None:
    """Cache AniList media metadata with smart TTL."""
    if not media_data or not isinstance(media_data, dict):
        return

    try:
        col = db.get_collection("anilist_meta_cache")
        now = datetime.now(UTC)

        status = media_data.get("status", "")
        next_ep = media_data.get("nextAiringEpisode")

        # Expiry calculations:
        if status in ["FINISHED", "CANCELLED"]:
            # Static metadata for finished anime is cached for 30 days
            expires_at = now + timedelta(days=30)
        elif next_ep and isinstance(next_ep, dict) and next_ep.get("airingAt"):
            # Airing anime expires 15 mins after the next episode airs, capped at 12h
            target_time = datetime.fromtimestamp(next_ep["airingAt"], tz=UTC) + timedelta(minutes=15)
            max_cap = now + timedelta(hours=12)
            expires_at = min(target_time, max_cap)
        elif status == "NOT_YET_RELEASED":
            expires_at = now + timedelta(days=2)
        else:
            expires_at = now + timedelta(hours=12)

        # Remove any sensitive/user-specific mediaListEntry before saving to public cache
        cached_payload = {k: v for k, v in media_data.items() if k != "mediaListEntry"}

        col.update_one(
            {"anilist_id": anilist_id},
            {
                "$set": {
                    "anilist_id": anilist_id,
                    "data": cached_payload,
                    "expires_at": expires_at,
                    "updated_at": now,
                }
            },
            upsert=True,
        )
    except Exception as e:
        logger.error("Failed to write to anilist_meta_cache for anilist_id=%s: %s", anilist_id, type(e).__name__)


def get_al_cover(aid: str | int | None) -> str:
    """Return cached AniList cover image URL from anilist_airing_cache if available."""
    if not aid:
        return ""
    try:
        col = db.get_collection("anilist_airing_cache")
        doc = col.find_one({"anilist_id": int(aid)})
        if doc and doc.get("coverImage"):
            return hd_cover_url(str(doc["coverImage"]))
    except Exception:
        pass
    return ""

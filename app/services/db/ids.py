from datetime import UTC, datetime, timedelta

from app.lib.log import get_logger

from .connection import db, id_cache_collection, id_fallback_misses_collection

logger = get_logger("idmap")


def get_cached_ids(kitsu_id: str) -> dict | None:
    try:
        if isinstance(kitsu_id, str):
            kitsu_id = kitsu_id.replace("kitsu:", "").strip()
        if not kitsu_id or len(kitsu_id) > 12:
            return None
        return id_cache_collection.find_one({"kitsu_id": int(kitsu_id)})
    except (ValueError, TypeError, OverflowError):
        return None


def get_authoritative_aliases_by_kitsu(kitsu_ids: set[str]) -> dict[str, dict[str, str]]:
    """Resolve local ID aliases for merging, excluding guesses and competing mappings."""
    ids = {int(value) for value in kitsu_ids if value.isascii() and value.isdecimal() and len(value) <= 12}
    if not ids:
        return {}
    query = {"kitsu_id": {"$in": [*ids, *(str(value) for value in ids)]}}
    projection = dict.fromkeys(("kitsu_id", "mal_id", "anilist_id", "simkl_id", "simkl"), 1)
    aliases = {}
    for collection, conditions in (
        (id_cache_collection, {
            "is_fallback": {"$ne": True},
            "$or": [{"expires_at": {"$gt": datetime.now(UTC)}}, {"expires_at": {"$exists": False}}],
        }),
        (db.fribb_mappings, {}),
    ):
        try:
            for doc in collection.find({**query, **conditions}, projection):
                fields = aliases.setdefault(str(doc["kitsu_id"]), {})
                for key in ("mal_id", "anilist_id", "simkl_id", "simkl"):
                    if doc.get(key):
                        fields.setdefault("simkl_id" if key == "simkl" else key, set()).add(str(doc[key]))
        except Exception as error:
            logger.warning("Could not load Kitsu aliases: %s", type(error).__name__)
            return {}
    return {
        kitsu_id: {field: next(iter(values)) for field, values in fields.items()}
        for kitsu_id, fields in aliases.items() if fields and all(len(values) == 1 for values in fields.values())
    }


def _find_by_tracker_id(tracker: str, value: str) -> dict | None:
    return id_cache_collection.find_one({f"{tracker}_id": str(value)}) or id_cache_collection.find_one(
        {"other_ids": f"{tracker}:{value}"}
    )


def get_cached_ids_by_mal(mal_id: str) -> dict | None:
    try:
        if not mal_id or len(str(mal_id)) > 12:
            return None
        return _find_by_tracker_id("mal", mal_id)
    except (ValueError, TypeError, OverflowError):
        return None


def get_cached_ids_by_mal_bulk(mal_ids: list[str]) -> dict[str, dict]:
    """Retrieve multiple cached ID mappings by MAL ID in a single MongoDB query."""
    if not mal_ids:
        return {}
    try:
        clean_ids = [str(m) for m in mal_ids if m and len(str(m)) <= 12]
        query_vals = clean_ids + [int(m) for m in clean_ids if str(m).isdigit() and len(str(m)) <= 12]
        docs = list(id_cache_collection.find({"mal_id": {"$in": query_vals}}))
        result = {}
        for d in docs:
            mid = str(d.get("mal_id") or "")
            if mid:
                result[mid] = d
        return result
    except Exception as e:
        logger.error("Failed bulk id_cache lookup by mal_id: %s", type(e).__name__)
        return {}


def get_cached_ids_by_anilist(anilist_id: str) -> dict | None:
    try:
        if not anilist_id or len(str(anilist_id)) > 12:
            return None
        return _find_by_tracker_id("anilist", anilist_id)
    except (ValueError, TypeError, OverflowError):
        return None


def get_cached_ids_by_simkl(simkl_id: str) -> dict | None:
    try:
        if not simkl_id or len(str(simkl_id)) > 12:
            return None
        query = {"$or": [{"simkl_id": str(simkl_id)}]}
        if str(simkl_id).isdigit() and len(str(simkl_id)) <= 12:
            query["$or"].append({"simkl_id": int(simkl_id)})
            query["$or"].append({"simkl": int(simkl_id)})
        return id_cache_collection.find_one(query)
    except Exception:
        return None


def fribb_row(field: str, value) -> dict | None:
    """Fribb's entry for an ID. If an ID is ever listed twice, the lowest Kitsu ID (the original entry) wins."""
    return db.fribb_mappings.find_one({field: value}, sort=[("kitsu_id", 1)])


def _known_ids(kitsu_id: int) -> dict:
    """MAL and AniList IDs already known for a show: saved ones first (guesses don't count), then Fribb's."""
    saved = id_cache_collection.find_one({"kitsu_id": kitsu_id}) or {}
    if saved.get("is_fallback"):
        saved = {}
    fribb = fribb_row("kitsu_id", kitsu_id) or {}
    known = {field: saved.get(field) or fribb.get(field) for field in ("mal_id", "anilist_id")}
    if ids_contradict((saved.get("mal_id"), saved.get("anilist_id")), (fribb.get("mal_id"), fribb.get("anilist_id"))):
        known = {field: saved.get(field) for field in known}
    return known


def ids_contradict(first: tuple, second: tuple) -> bool:
    """Whether two (mal_id, anilist_id) pairs name different shows on a tracker both of them know."""
    return any(a and b and str(a) != str(b) for a, b in zip(first, second, strict=True))


def cache_ids(
    kitsu_id: str,
    mal_id: str | None,
    anilist_id: str | None,
    simkl_id: str | None = None,
    imdb_id: str | None = None,
    tmdb_id: str | None = None,
    tvdb_id: str | None = None,
):
    try:
        if kitsu_id and len(str(kitsu_id)) > 12:
            return
        now = datetime.now(UTC).replace(tzinfo=None)
        doc = {
            "kitsu_id": int(kitsu_id) if kitsu_id else None,
            "mal_id": str(mal_id) if mal_id else None,
            "anilist_id": str(anilist_id) if anilist_id else None,
            "simkl_id": str(simkl_id) if simkl_id else None,
            "imdb_id": str(imdb_id) if imdb_id else None,
            "tmdb_id": str(tmdb_id) if tmdb_id else None,
            "tvdb_id": str(tvdb_id) if tvdb_id else None,
            "updated_at": now,
        }
        # Filter out None kitsu_id
        if doc["kitsu_id"] is None:
            return
        # A known ID is never replaced. Trackers can split what Kitsu has as one show, so the other part's ID
        # is kept next to it: it still finds this show, without taking over its tracker updates.
        other_ids = []
        for field, known in _known_ids(doc["kitsu_id"]).items():
            if known and doc[field] and doc[field] != str(known):
                other_ids.append(f"{field.removesuffix('_id')}:{doc[field]}")
                doc[field] = str(known)
        update_fields = {k: v for k, v in doc.items() if v is not None}
        id_cache_collection.update_one(
            {"kitsu_id": doc["kitsu_id"]},
            {
                "$set": update_fields,
                "$setOnInsert": {
                    "expires_at": now + timedelta(days=7),
                    "created_at": now,
                },
                "$unset": {"is_fallback": ""},
                **({"$addToSet": {"other_ids": {"$each": other_ids}}} if other_ids else {}),
            },
            upsert=True,
        )
    except Exception as e:
        logger.error("Cache write error: %s", type(e).__name__)


def mark_ids_checked(kitsu_id: str, hours: int):
    """Remember that the sources were asked for a show's missing ID, so they aren't asked again for some hours."""
    until = datetime.now(UTC).replace(tzinfo=None) + timedelta(hours=hours)
    try:
        id_cache_collection.update_one({"kitsu_id": int(kitsu_id)}, {"$set": {"ids_checked_until": until}})
    except Exception as e:
        logger.error("mark_ids_checked write error: %s", type(e).__name__)


def attach_simkl_id(kitsu_id: str, simkl_id: str):
    """
    Attaches simkl_id to an existing id_cache doc without touching mal_id/anilist_id.
    Never upserts, and never replaces a different simkl_id already stored on the doc.
    """
    try:
        if not kitsu_id or not simkl_id or len(str(kitsu_id)) > 12:
            return
        id_cache_collection.update_one(
            {
                "kitsu_id": int(kitsu_id),
                "$or": [{"simkl_id": {"$exists": False}}, {"simkl_id": None}, {"simkl_id": str(simkl_id)}],
            },
            {"$set": {"simkl_id": str(simkl_id)}},
        )
    except Exception as e:
        logger.error("attach_simkl_id write error: %s", type(e).__name__)


def cache_fallback_ids(
    kitsu_id: str,
    mal_id: str | None,
    anilist_id: str | None,
    simkl_id: str | None = None,
):
    """
    Caches an unverified title-fallback guess.
    CRITICAL: Uses $setOnInsert so that if ANY document already exists for kitsu_id,
    it is NEVER modified or overwritten by a guess.
    Expires quickly (3 days) to allow authoritative sources to backfill.
    """
    try:
        if not kitsu_id or len(str(kitsu_id)) > 12:
            return
        kid = int(kitsu_id) if kitsu_id else None
        if not kid:
            return
        now = datetime.now(UTC).replace(tzinfo=None)
        id_cache_collection.update_one(
            {"kitsu_id": kid},
            {
                "$setOnInsert": {
                    "kitsu_id": kid,
                    "mal_id": str(mal_id) if mal_id else None,
                    "anilist_id": str(anilist_id) if anilist_id else None,
                    "simkl_id": str(simkl_id) if simkl_id else None,
                    "is_fallback": True,
                    "created_at": now,
                    "updated_at": now,
                    "expires_at": now + timedelta(days=3),
                }
            },
            upsert=True,
        )
    except Exception as e:
        logger.error("cache_fallback_ids write error: %s", type(e).__name__)


def record_fallback_miss(source: str, source_id: str, reason: str = "", ttl_hours: int = 24):
    """
    Records a negative cache entry (24 hours by default) to prevent repeated fallback searches
    and API rate limiting for anime that have no Kitsu entry. Use a short ttl_hours for
    failures that may be transient (upstream timeouts, rate limits).
    """
    try:
        if not source or not source_id:
            return
        now = datetime.now(UTC).replace(tzinfo=None)
        id_fallback_misses_collection.update_one(
            {"source": str(source), "source_id": str(source_id)},
            {
                "$set": {
                    "source": str(source),
                    "source_id": str(source_id),
                    "reason": str(reason),
                    "updated_at": now,
                    "expires_at": now + timedelta(hours=ttl_hours),
                },
                "$setOnInsert": {"created_at": now},
            },
            upsert=True,
        )
    except Exception as e:
        logger.error("record_fallback_miss write error: %s", type(e).__name__)


def is_fallback_miss(source: str, source_id: str) -> bool:
    """Checks whether a negative fallback cache entry is active."""
    try:
        if not source or not source_id:
            return False
        doc = id_fallback_misses_collection.find_one({"source": str(source), "source_id": str(source_id)})
        return doc is not None
    except Exception as e:
        logger.error("is_fallback_miss read error: %s", type(e).__name__)
        return False

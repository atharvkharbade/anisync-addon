from datetime import UTC, datetime, timedelta

from pymongo.errors import DuplicateKeyError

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


def _find_by_tracker_id(field: str, value: str) -> dict | None:
    return id_cache_collection.find_one({field: str(value)}) or _find_other_part(field, str(value))


def _find_other_part(field: str, value: str) -> dict | None:
    """The row of the show an ID is another part of, with that part's own IDs."""
    row = id_cache_collection.find_one({f"other_parts.{field}": value})
    if not row:
        return None
    # Sources can each know only some of the part's IDs, so join the entries that share one and don't disagree.
    part = {field: value}
    for _ in row["other_parts"]:
        for entry in row["other_parts"]:
            shared = part.keys() & entry.keys()
            if shared and all(part[name] == entry[name] for name in shared):
                part.update(entry)
    return {**row, **{name: part.get(name) for name in ("mal_id", "anilist_id", "simkl_id")}, "is_other_part": True}


def get_cached_ids_by_mal(mal_id: str) -> dict | None:
    try:
        if not mal_id or len(str(mal_id)) > 12:
            return None
        return _find_by_tracker_id("mal_id", mal_id)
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
        return _find_by_tracker_id("anilist_id", anilist_id)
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
        return id_cache_collection.find_one(query) or _find_other_part("simkl_id", str(simkl_id))
    except Exception:
        return None


def fribb_row(field: str, value) -> dict | None:
    """Fribb's entry for an ID. If an ID is ever listed twice, the lowest Kitsu ID (the original entry) wins."""
    return db.fribb_mappings.find_one({field: value}, sort=[("kitsu_id", 1)])


def ids_contradict(first: tuple, second: tuple) -> bool:
    """Whether two (mal_id, anilist_id) pairs name different shows on a tracker both of them know."""
    return any(a and b and str(a) != str(b) for a, b in zip(first, second, strict=True))


def is_listed_elsewhere(field: str, value: str | None, kitsu_id) -> bool:
    """Whether Fribb lists this MAL or AniList ID under another show."""
    row = fribb_row(field, str(value)) if value else None
    return bool(row) and row["kitsu_id"] != int(kitsu_id)


def _known_pair(saved: dict, kitsu_id: int) -> tuple[str | None, str | None]:
    """(mal_id, anilist_id) already known for a show: the saved ones, with gaps filled from Fribb if they agree."""
    fribb = fribb_row("kitsu_id", kitsu_id) or {}
    pair, listed = ((row.get("mal_id"), row.get("anilist_id")) for row in (saved, fribb))
    return pair if ids_contradict(pair, listed) else (pair[0] or listed[0], pair[1] or listed[1])


def _upsert_row(kitsu_id: int, update: dict):
    """Update a show's row, creating it if needed. The fixed _id keeps two workers from creating it twice."""
    update = {**update, "$setOnInsert": {**update["$setOnInsert"], "_id": f"kitsu:{kitsu_id}"}}
    try:
        id_cache_collection.update_one({"kitsu_id": kitsu_id}, update, upsert=True)
    except DuplicateKeyError:
        id_cache_collection.update_one({"kitsu_id": kitsu_id}, update)


def _merge_answer(kitsu_id: int, saved: dict, answer: tuple, ids: dict) -> tuple[tuple, dict]:
    """((mal_id, anilist_id), MongoDB update) for saving an answer next to what is saved. See cache_ids."""
    was_guess = bool(saved.get("is_fallback"))
    if was_guess:
        saved = {}
    known = _known_pair(saved, kitsu_id)
    names = ("mal_id", "anilist_id")
    update = {}
    if ids_contradict(known, answer):
        pair, fields = known, {}
        part = {
            field: value
            for field, value in zip(names, answer, strict=True)
            if value and not is_listed_elsewhere(field, value, kitsu_id)
        }
        if ids_contradict(known, (part.get("mal_id"), part.get("anilist_id"))):
            if ids["simkl_id"]:
                part["simkl_id"] = str(ids["simkl_id"])
            update["$addToSet"] = {"other_parts": part}
    else:
        pair = tuple(
            have or (None if is_listed_elsewhere(field, new, kitsu_id) else new)
            for field, have, new in zip(names, known, answer, strict=True)
        )
        fields = {**ids, "simkl_id": saved.get("simkl_id") or ids["simkl_id"]}
    fields = {field: str(value) for field, value in {**fields, **dict(zip(names, pair, strict=True))}.items() if value}
    update["$set"] = fields
    # Nothing of a guess may survive next to a real match.
    guessed = (*names, "simkl_id") if was_guess else ()
    update["$unset"] = {field: "" for field in ("is_fallback", *guessed) if field not in fields}
    return pair, update


def cache_ids(
    kitsu_id: str,
    mal_id: str | None,
    anilist_id: str | None,
    simkl_id: str | None = None,
    imdb_id: str | None = None,
    tmdb_id: str | None = None,
    tvdb_id: str | None = None,
) -> tuple[str | None, str | None]:
    """
    Saves an answer about a show and returns its (mal_id, anilist_id).
    Known IDs are never replaced; only a title guess is. An answer that contradicts them fills no gaps either:
    trackers can split what Kitsu has as one show, so its IDs are kept together as another part of the show.
    That part still finds the show, and progress for it goes to its own IDs.
    """
    answer = (str(mal_id) if mal_id else None, str(anilist_id) if anilist_id else None)
    try:
        if not kitsu_id or len(str(kitsu_id)) > 12:
            return answer
        kitsu_id = int(kitsu_id)
        now = datetime.now(UTC).replace(tzinfo=None)
        ids = {"simkl_id": simkl_id, "imdb_id": imdb_id, "tmdb_id": tmdb_id, "tvdb_id": tvdb_id}
        for _ in range(5):
            saved = id_cache_collection.find_one({"kitsu_id": kitsu_id}) or {}
            pair, update = _merge_answer(kitsu_id, saved, answer, ids)
            if any(answer) and not any(pair):
                return pair  # Every ID belongs to another show, so nothing in this answer is about this one.
            if not saved:
                _upsert_row(kitsu_id, {"$setOnInsert": {"expires_at": now + timedelta(days=7), "created_at": now}})
            update["$set"] = {"updated_at": now, **update["$set"]}
            # Only applies while the row is as it was read: another worker may have saved an answer meanwhile.
            unchanged = {field: saved.get(field) for field in ("mal_id", "anilist_id", "simkl_id", "is_fallback")}
            if id_cache_collection.update_one({"kitsu_id": kitsu_id, **unchanged}, update).matched_count:
                return pair
        logger.warning("Could not save kitsu_id=%s: the row kept changing", kitsu_id)
    except Exception as e:
        logger.error("Cache write error: %s", type(e).__name__)
    return answer


def cache_art_ids(kitsu_id: str, **art_ids):
    """Saves a show's artwork IDs (imdb_id, tmdb_id, tvdb_id) without vouching for its tracker IDs."""
    try:
        now = datetime.now(UTC).replace(tzinfo=None)
        _upsert_row(int(kitsu_id), {
            "$set": {"updated_at": now, **{field: str(value) for field, value in art_ids.items() if value}},
            "$setOnInsert": {"expires_at": now + timedelta(days=7), "created_at": now},
        })
    except Exception as e:
        logger.error("cache_art_ids write error: %s", type(e).__name__)


def mark_ids_checked(kitsu_id: str, hours: int):
    """Remember that the sources were asked for a show's missing ID, so they aren't asked again for some hours."""
    until = datetime.now(UTC).replace(tzinfo=None) + timedelta(hours=hours)
    try:
        id_cache_collection.update_one({"kitsu_id": int(kitsu_id)}, {"$set": {"ids_checked_until": until}})
    except Exception as e:
        logger.error("mark_ids_checked write error: %s", type(e).__name__)


def attach_simkl_id(kitsu_id: str, simkl_id: str, mal_id: str | None = None, anilist_id: str | None = None):
    """
    Attaches simkl_id to an existing id_cache doc without touching mal_id/anilist_id.
    Never upserts, and never replaces a different simkl_id already stored on the doc.
    mal_id and anilist_id are Simkl's own: if they name another part of the show, the Simkl ID goes to that part.
    """
    try:
        if not kitsu_id or not simkl_id or len(str(kitsu_id)) > 12:
            return
        saved = id_cache_collection.find_one({"kitsu_id": int(kitsu_id)})
        if saved and ids_contradict((saved.get("mal_id"), saved.get("anilist_id")), (mal_id, anilist_id)):
            if not saved.get("is_fallback"):
                cache_ids(kitsu_id, mal_id, anilist_id, simkl_id=simkl_id)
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
        _upsert_row(kid, {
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
        })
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

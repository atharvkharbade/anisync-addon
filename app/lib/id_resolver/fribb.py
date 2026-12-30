from datetime import UTC, datetime, timedelta

import httpx
from pymongo.errors import DuplicateKeyError

from app.lib.log import get_logger
from app.services.db import db

from .constants import FRIBB_API

logger = get_logger("idmap")
_SCHEMA_VERSION = 4

# Entries Fribb links to the wrong show or part, checked against MAL, AniList and Kitsu (2026-12-30):
# Kitsu ID -> (field, Fribb's wrong ID, right ID). One only applies while Fribb still has the wrong ID.
_CORRECTIONS = {
    50104: ("mal_id", "62312", "65066"),  # Sekiro: No Defeat (TV), not the movie
    50429: ("mal_id", "64378", "62987"),  # Hokuto no Ken: Ken'ougun Zako-tachi no Banka, not part 2
    50803: ("mal_id", None, "64378"),  # Hokuto no Ken: Ken'ougun Zako-tachi no Banka part 2
    41746: ("anilist_id", "199801", "139266"),  # Hana (2008), not the 2025 song
    8303: ("anilist_id", "209018", "20831"),  # Cross Road (2014 film), not a music video
    8488: ("anilist_id", "20900", "20837"),  # Ao Haru Ride OVA, episode 1 (AniList has one entry per episode)
    49847: ("anilist_id", "190327", "210482"),  # Steel Ball Run, episodes 2-12 (AniList has episode 1 apart)
}


def clean_id(val) -> str | None:
    if not val:
        return None
    if isinstance(val, list):
        val = val[0] if val else None
    if not val:
        return None
    val = str(val).strip()
    if val.startswith("[") and val.endswith("]"):
        import ast

        try:
            lst = ast.literal_eval(val)
            if isinstance(lst, list) and len(lst) > 0:
                val = str(lst[0]).strip()
        except Exception:
            val = val.strip("[]'\" ")
    return val.strip("'\" ")


def correct_entry(doc: dict) -> dict:
    field, wrong, right = _CORRECTIONS.get(doc["kitsu_id"], (None, None, None))
    if field and doc.get(field) == wrong:
        doc[field] = right
    return doc


def _forget_wrong_matches(docs: list[dict]) -> None:
    """Drop saved matches that contradict the list, so they are matched again."""
    fields = ("mal_id", "anilist_id")
    listed = {doc["kitsu_id"]: doc for doc in docs}
    # As in fribb_row, the lowest Kitsu ID wins if an ID is listed twice.
    newest_first = sorted(docs, key=lambda doc: doc["kitsu_id"], reverse=True)
    owner = {(field, doc[field]): doc["kitsu_id"] for doc in newest_first for field in fields if doc.get(field)}
    wrong = []
    for row in db.id_cache.find({}, {"kitsu_id": 1, "mal_id": 1, "anilist_id": 1}):
        kitsu_id, entry = row.get("kitsu_id"), listed.get(row.get("kitsu_id"), {})
        for field in fields:
            saved = str(row.get(field) or "")
            if (saved and (entry.get(field) or saved) != saved) or owner.get((field, saved), kitsu_id) != kitsu_id:
                wrong.append(row["_id"])
                break
    if wrong:
        db.id_cache.delete_many({"_id": {"$in": wrong}})
        logger.info("Dropped %d saved matches that contradict Fribb", len(wrong))


def _fribb_is_current() -> bool:
    meta = db.fribb_meta.find_one({"key": "last_updated"})
    return bool(
        meta
        and meta.get("schema_version") == _SCHEMA_VERSION
        and datetime.now(UTC).replace(tzinfo=None) - meta["timestamp"] < timedelta(hours=24)
    )


async def ensure_fribb_mappings(client: httpx.AsyncClient):
    """
    Ensures that the fribb_mappings collection has been populated and updated
    within the last 24 hours. Does an atomic swap to avoid query disruption.
    """
    now = datetime.now(UTC).replace(tzinfo=None)
    try:
        if _fribb_is_current():
            return
    except Exception as e:
        logger.error("Failed to query Fribb metadata: %s", type(e).__name__)

    # Acquire distributed lock in MongoDB to prevent multi-worker races
    try:
        # Check for active rebuild lock (not stale)
        lock = db.fribb_meta.find_one({"key": "rebuild_lock"})
        if lock:
            locked_at = lock.get("locked_at")
            if locked_at and (now - locked_at) < timedelta(minutes=10):
                # On cold start (no mappings yet), briefly wait for rebuilding worker to finish
                # rather than immediately returning with an empty database
                if db.fribb_mappings.count_documents({}) == 0:
                    import asyncio

                    for _ in range(15):
                        await asyncio.sleep(0.5)
                        if db.fribb_mappings.count_documents({}) > 0:
                            return
                        if not db.fribb_meta.find_one({"key": "rebuild_lock"}):
                            break
                    if db.fribb_mappings.count_documents({}) > 0:
                        return
                logger.info("Another worker is currently rebuilding Fribb mappings. Skipping.")
                return
            else:
                logger.warning("Stale Fribb rebuild lock detected. Removing it.")
                db.fribb_meta.delete_one({"_id": lock["_id"], "locked_at": locked_at})

        # Atomically acquire rebuild lock
        res = db.fribb_meta.find_one_and_update(
            {"key": "rebuild_lock"},
            {"$setOnInsert": {"_id": "rebuild_lock", "key": "rebuild_lock", "locked_at": now}},
            upsert=True,
            return_document=False,
        )
        if res is not None:
            if db.fribb_mappings.count_documents({}) == 0:
                import asyncio

                for _ in range(15):
                    await asyncio.sleep(0.5)
                    if db.fribb_mappings.count_documents({}) > 0:
                        return
                    if not db.fribb_meta.find_one({"key": "rebuild_lock"}):
                        break
                if db.fribb_mappings.count_documents({}) > 0:
                    return
            logger.info("Another worker acquired the Fribb rebuild lock. Skipping.")
            return
    except DuplicateKeyError:
        logger.info("Another worker acquired the Fribb rebuild lock. Skipping.")
        return
    except Exception as e:
        logger.error("Failed to acquire Fribb rebuild lock: %s", type(e).__name__)
        return

    try:
        # Recheck last_updated after acquiring lock
        try:
            if _fribb_is_current():
                return
        except Exception:
            pass

        logger.info("Updating local Fribb mappings database cache...")
        try:
            resp = await client.get(FRIBB_API, timeout=15)
            resp.raise_for_status()

            def rebuild() -> None:
                # Parsing, the bulk insert, index builds and the rename run on a worker thread so the
                # event loop keeps serving requests during the rebuild.
                entries = resp.json()
                docs = []

                for entry in entries:
                    kitsu_id = entry.get("kitsu_id")
                    if kitsu_id is not None:
                        mal_id = entry.get("mal_id")
                        anilist_id = entry.get("anilist_id")
                        simkl_id = entry.get("simkl_id")
                        imdb_id = entry.get("imdb_id")
                        tvdb_id = entry.get("tvdb_id")

                        tmdb_obj = entry.get("themoviedb_id")
                        tmdb_tv_id = clean_id(tmdb_obj.get("tv")) if isinstance(tmdb_obj, dict) else None
                        tmdb_movie_id = clean_id(tmdb_obj.get("movie")) if isinstance(tmdb_obj, dict) else None
                        tmdb_id = tmdb_tv_id or tmdb_movie_id if isinstance(tmdb_obj, dict) else clean_id(tmdb_obj)

                        doc = {
                            "kitsu_id": int(kitsu_id),
                            "mal_id": str(mal_id) if mal_id is not None else None,
                            "anilist_id": str(anilist_id) if anilist_id is not None else None,
                            "simkl_id": str(simkl_id) if simkl_id is not None else None,
                            "imdb_id": clean_id(imdb_id),
                            "tmdb_id": tmdb_id,
                            "tmdb_tv_id": tmdb_tv_id,
                            "tmdb_movie_id": tmdb_movie_id,
                            "tvdb_id": clean_id(tvdb_id),
                        }
                        season = entry.get("season")
                        tvdb_season = season.get("tvdb") if isinstance(season, dict) else None
                        if type(tvdb_season) is int and tvdb_season > 0:
                            doc["tvdb_season"] = tvdb_season
                        docs.append(correct_entry(doc))

                if docs:
                    temp_coll = db.get_collection("fribb_mappings_temp")
                    temp_coll.drop()
                    temp_coll.insert_many(docs)
                    temp_coll.create_index("kitsu_id")
                    temp_coll.create_index("mal_id")
                    temp_coll.create_index("anilist_id")
                    temp_coll.create_index("simkl_id")
                    temp_coll.create_index("imdb_id")
                    temp_coll.create_index("tmdb_id")
                    temp_coll.create_index("tmdb_tv_id")
                    temp_coll.create_index("tmdb_movie_id")

                    # Swap collections atomically
                    temp_coll.rename("fribb_mappings", dropTarget=True)
                    _forget_wrong_matches(docs)

                    db.fribb_meta.update_one(
                        {"key": "last_updated"},
                        {"$set": {"timestamp": datetime.now(UTC).replace(tzinfo=None), "schema_version": _SCHEMA_VERSION}},
                        upsert=True,
                    )
                    logger.info("Successfully updated Fribb mappings with %d entries.", len(docs))

            import asyncio

            await asyncio.to_thread(rebuild)
        except Exception as e:
            logger.error("Failed to update Fribb mappings cache: %s", type(e).__name__)
    finally:
        try:
            db.fribb_meta.delete_one({"_id": "rebuild_lock", "locked_at": now})
        except Exception as e:
            logger.error("Failed to release Fribb rebuild lock: %s", type(e).__name__)

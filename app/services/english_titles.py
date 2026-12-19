"""Cached Kitsu ID -> English title overrides (from AniZip on meta load or AniList in background)."""

import asyncio
from datetime import UTC, datetime, timedelta

from app.api import anilist as anilist_api
from app.lib.log import get_logger
from app.services.db import db

logger = get_logger("catalog")
COLLECTION = "english_title_cache"
FOUND_DAYS = 14
MISSING_DAYS = 7
_inflight: set[str] = set()

_ANILIST_BATCH_QUERY = """
query ($ids: [Int]) {
  Page(perPage: 50) {
    media(id_in: $ids, type: ANIME) {
      id
      title {
        english
      }
    }
  }
}
"""


def tidy_english_title(title: str | None) -> str:
    """Trim and fix AniZip's stray backtick apostrophes ("Journey`s End")."""
    return title.strip().replace("`", "\u2019") if isinstance(title, str) else ""


def clean_kitsu_id(val: str | int | None) -> str | None:
    if val is None or isinstance(val, bool):
        return None
    cleaned = str(val).removeprefix("kitsu:").strip()
    return cleaned if cleaned else None


def read_english_titles_cache(kitsu_ids: set[str] | list[str]) -> dict[str, str | None]:
    """Bulk-read non-expired entries. Keys present with None mean a cached miss (no warm needed)."""
    keys = [kid for raw in (kitsu_ids or ()) if (kid := clean_kitsu_id(raw))]
    if not keys:
        return {}
    keys = list(dict.fromkeys(keys))
    now = datetime.now(UTC)
    found: dict[str, str | None] = {}
    try:
        for doc in db.get_collection(COLLECTION).find(
            {"_id": {"$in": keys}, "expires_at": {"$gt": now}},
            {"title": 1},
        ):
            doc_id = doc.get("_id")
            if isinstance(doc_id, str) and doc_id:
                raw_title = doc.get("title")
                found[doc_id] = tidy_english_title(raw_title) or None
    except Exception as exc:
        logger.debug("english_title_cache read failed: %s", type(exc).__name__)
    return found


def save_english_title(kitsu_id: str | int | None, title: str | None) -> None:
    kid = clean_kitsu_id(kitsu_id)
    cleaned = tidy_english_title(title)
    if not kid or not cleaned:
        return
    try:
        db.get_collection(COLLECTION).update_one(
            {"_id": kid},
            {"$set": {"title": cleaned, "expires_at": datetime.now(UTC) + timedelta(days=FOUND_DAYS)}},
            upsert=True,
        )
    except Exception as exc:
        logger.debug("english_title_cache write failed for %s: %s", kid, type(exc).__name__)


def _write_entries(entries: dict[str, str | None]) -> None:
    if not entries:
        return
    now = datetime.now(UTC)
    col = db.get_collection(COLLECTION)
    for kid, val in entries.items():
        try:
            col.update_one(
                {"_id": kid},
                {"$set": {"title": val, "expires_at": now + timedelta(days=FOUND_DAYS if val else MISSING_DAYS)}},
                upsert=True,
            )
        except Exception as exc:
            logger.debug("english_title_cache write failed for %s: %s", kid, type(exc).__name__)


async def bg_warm_english_titles(kitsu_ids: list[str]) -> None:
    """Resolve missing Kitsu IDs -> AniList English titles via fribb_mappings in background."""
    cleaned = [kid for raw in (kitsu_ids or ()) if (kid := clean_kitsu_id(raw))]
    if not cleaned:
        return
    pending = [kid for kid in dict.fromkeys(cleaned) if kid not in _inflight]
    if not pending:
        return

    _inflight.update(pending)
    try:
        cached = await asyncio.to_thread(read_english_titles_cache, pending)
        missing = [kid for kid in pending if kid not in cached]
        if not missing:
            return

        query_vals: list[str | int] = []
        for kid in missing:
            query_vals.append(kid)
            if kid.isdigit():
                query_vals.append(int(kid))

        kitsu_to_al: dict[str, int] = {}
        try:
            docs = await asyncio.to_thread(
                lambda: list(
                    db.get_collection("fribb_mappings").find(
                        {"kitsu_id": {"$in": query_vals}, "anilist_id": {"$nin": [None, ""]}},
                        {"kitsu_id": 1, "anilist_id": 1, "_id": 0},
                    )
                )
            )
            for doc in docs:
                kid = clean_kitsu_id(doc.get("kitsu_id"))
                raw_al = str(doc.get("anilist_id") or "").strip()
                if kid and raw_al.isdigit() and int(raw_al) > 0:
                    kitsu_to_al.setdefault(kid, int(raw_al))
        except Exception as exc:
            logger.debug("english_title_cache mapping lookup failed: %s", type(exc).__name__)
            return

        to_write: dict[str, str | None] = {}
        for kid in missing:
            if kid not in kitsu_to_al:
                to_write[kid] = None

        al_ids = list(dict.fromkeys(kitsu_to_al.values()))
        al_to_kitsu: dict[int, list[str]] = {}
        for kid, aid in kitsu_to_al.items():
            al_to_kitsu.setdefault(aid, []).append(kid)

        for idx in range(0, len(al_ids), 50):
            batch_ids = al_ids[idx : idx + 50]
            try:
                data = await anilist_api._gql(None, _ANILIST_BATCH_QUERY, {"ids": batch_ids})
            except Exception as exc:
                logger.debug("AniList batch English title warm skipped: %s", type(exc).__name__)
                continue

            returned: dict[int, str | None] = {}
            media_list = (((data or {}).get("data") or {}).get("Page") or {}).get("media") or []
            for item in media_list:
                if not isinstance(item, dict) or not item.get("id"):
                    continue
                aid = int(item["id"])
                raw_en = (item.get("title") or {}).get("english")
                en = raw_en.strip() if isinstance(raw_en, str) and raw_en.strip() else None
                returned[aid] = en

            # Avoid overwriting an AniZip-derived title saved while the batch request was in flight.
            batch_kids = [kid for aid in batch_ids for kid in al_to_kitsu.get(aid, ())]
            already = await asyncio.to_thread(read_english_titles_cache, batch_kids) if batch_kids else {}
            for aid in batch_ids:
                en = returned.get(aid)
                for kid in al_to_kitsu.get(aid, ()):
                    if kid not in already or (en and already.get(kid) is None):
                        to_write[kid] = en

        if to_write:
            await asyncio.to_thread(_write_entries, to_write)
    finally:
        _inflight.difference_update(pending)

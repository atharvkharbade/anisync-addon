"""Cached TMDB series backdrops for landscape sequel catalog cards."""

import asyncio
from datetime import UTC, datetime, timedelta

from app.lib.log import get_logger
from app.services.db import db
from app.services.http import get_client
from app.services.tmdb_credits import _slots, has_credentials
from config import Config

logger = get_logger("meta")
COLLECTION = "tmdb_images_cache"
FOUND_DAYS = 14
MISSING_DAYS = 7
MIN_WIDTH = 1280
_TEXTLESS_LANGS = (None, "", "xx")
_inflight: dict[str, asyncio.Task] = {}


def _serialize_backdrops(payload: dict) -> list[dict]:
    serialized: list[dict] = []
    for item in payload.get("backdrops") or []:
        if not isinstance(item, dict):
            continue
        path = item.get("file_path")
        width = item.get("width")
        if not isinstance(path, str) or not path.startswith("/") or type(width) is not int or width < MIN_WIDTH:
            continue
        lang = item.get("iso_639_1")
        try:
            votes = float(item.get("vote_average") or 0)
        except (TypeError, ValueError):
            votes = 0.0
        try:
            vote_count = int(item.get("vote_count") or 0)
        except (TypeError, ValueError):
            vote_count = 0
        serialized.append({
            "path": path,
            "width": width,
            "lang": lang if isinstance(lang, str) and lang else None,
            "votes": votes,
            "vote_count": vote_count,
        })
    return serialized


def rank_tmdb_backdrops(backdrops: list[dict] | None) -> list[str]:
    """Return distinct w1280 backdrop URLs ranked textless-first, then by votes and width."""
    candidates: list[tuple[tuple[int, float, int, int], str]] = []
    for item in backdrops or ():
        if not isinstance(item, dict):
            continue
        path = item.get("path")
        width = item.get("width")
        if not isinstance(path, str) or not path.startswith("/") or type(width) is not int or width < MIN_WIDTH:
            continue
        try:
            votes = float(item.get("votes") or 0)
        except (TypeError, ValueError):
            votes = 0.0
        try:
            vote_count = int(item.get("vote_count") or 0)
        except (TypeError, ValueError):
            vote_count = 0
        score = (1 if item.get("lang") in _TEXTLESS_LANGS else 0, votes, vote_count, width)
        candidates.append((score, f"https://image.tmdb.org/t/p/w1280{path}"))
    candidates.sort(key=lambda pair: pair[0], reverse=True)
    return list(dict.fromkeys(url for _, url in candidates))


def read_tmdb_images_cache(tmdb_ids: set[str] | list[str]) -> dict[str, list[dict]]:
    if not tmdb_ids:
        return {}
    keys = [f"tv:{tid}" for tid in tmdb_ids if tid]
    if not keys:
        return {}
    now = datetime.now(UTC)
    found: dict[str, list[dict]] = {}
    try:
        for doc in db.get_collection(COLLECTION).find({"_id": {"$in": keys}, "expires_at": {"$gt": now}}, {"backdrops": 1}):
            doc_id = doc.get("_id")
            if isinstance(doc_id, str) and doc_id.startswith("tv:") and isinstance(doc.get("backdrops"), list):
                found[doc_id[3:]] = doc["backdrops"]
    except Exception as exc:
        logger.warning("TMDB images cache read failed: %s", type(exc).__name__)
    return found


async def _fetch(tmdb_id: str) -> list[dict]:
    token, key = Config.TMDB_READ_TOKEN, Config.TMDB_API_KEY
    params = {"include_image_language": "xx,en,null"}
    if not token:
        params["api_key"] = key
    async with _slots:
        response = await get_client().get(
            f"https://api.themoviedb.org/3/tv/{tmdb_id}/images",
            headers={"Authorization": f"Bearer {token}"} if token else {},
            params=params,
            timeout=10,
        )
    if response.status_code == 404:
        backdrops, days = [], MISSING_DAYS
    else:
        response.raise_for_status()
        payload = response.json()
        backdrops = _serialize_backdrops(payload if isinstance(payload, dict) else {})
        days = FOUND_DAYS if backdrops else MISSING_DAYS
    await asyncio.to_thread(
        db.get_collection(COLLECTION).update_one,
        {"_id": f"tv:{tmdb_id}"},
        {"$set": {"backdrops": backdrops, "expires_at": datetime.now(UTC) + timedelta(days=days)}},
        upsert=True,
    )
    return backdrops


def _start(tmdb_id: str) -> asyncio.Task:
    task = _inflight.get(tmdb_id)
    if task is None or task.done():
        task = asyncio.create_task(_fetch(tmdb_id))
        _inflight[tmdb_id] = task
        task.add_done_callback(lambda done: (_inflight.pop(tmdb_id, None), done.cancelled() or done.exception()))
    return task


async def fetch_tmdb_tv_images(tmdb_id: str) -> list[dict]:
    if not has_credentials() or not tmdb_id:
        return []
    return await _start(str(tmdb_id))


async def bg_warm_tmdb_images(tmdb_ids: list[str]) -> None:
    if not has_credentials() or not tmdb_ids:
        return

    async def warm_one(tid: str) -> None:
        if not tid:
            return
        try:
            await fetch_tmdb_tv_images(tid)
        except Exception as exc:
            logger.debug("TMDB image warm skipped for tv:%s: %s", tid, type(exc).__name__)

    await asyncio.gather(*(warm_one(str(tid)) for tid in tmdb_ids), return_exceptions=True)

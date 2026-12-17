"""Cached TMDB backdrops and logos for sequel cards and localized show-page logos."""

import asyncio
from datetime import UTC, datetime, timedelta

from app.lib.languages import get_anizp_language_key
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


def _normalize_ref(ref_or_id: str | int | None) -> str | None:
    if ref_or_id is None or isinstance(ref_or_id, bool):
        return None
    raw = str(ref_or_id).strip()
    if not raw:
        return None
    if ":" in raw:
        media, _, tid = raw.partition(":")
        media = media.strip().lower()
        tid = tid.strip()
        if media in ("tv", "movie") and tid.isdigit() and tid != "0":
            return f"{media}:{tid}"
        return None
    return f"tv:{raw}" if raw.isdigit() and raw != "0" else None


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


def _serialize_logos(payload: dict) -> list[dict]:
    serialized: list[dict] = []
    for item in payload.get("logos") or []:
        if not isinstance(item, dict):
            continue
        path = item.get("file_path")
        if not isinstance(path, str) or not path.startswith("/"):
            continue
        raw_lang = item.get("iso_639_1")
        lang = raw_lang.strip().lower() if isinstance(raw_lang, str) and raw_lang.strip() else None
        width = item.get("width") if type(item.get("width")) is int else 0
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
            "lang": lang,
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
        # The images call now returns every language (for logos); keep backdrops to textless or English art.
        if item.get("lang") not in _TEXTLESS_LANGS and item.get("lang") != "en":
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


def wanted_logo_language(title_language: str | None, metadata_language: str | None) -> str:
    if isinstance(title_language, str) and title_language.strip().lower() == "japanese":
        return "ja"
    code = get_anizp_language_key(metadata_language).split("-", 1)[0].strip().lower()
    return code or "en"


def pick_tmdb_logo(logos: list[dict] | None, lang: str) -> str | None:
    target = (lang or "").strip().lower()
    if not target or not logos:
        return None
    candidates: list[tuple[tuple[int, float, int, int], str]] = []
    for item in logos:
        if not isinstance(item, dict):
            continue
        item_lang = (item.get("lang") or "").strip().lower()
        path = item.get("path")
        if item_lang != target or not isinstance(path, str) or not path.startswith("/"):
            continue
        width = item.get("width") if type(item.get("width")) is int else 0
        try:
            votes = float(item.get("votes") or 0)
        except (TypeError, ValueError):
            votes = 0.0
        try:
            vote_count = int(item.get("vote_count") or 0)
        except (TypeError, ValueError):
            vote_count = 0
        non_svg = 0 if path.lower().endswith(".svg") else 1
        candidates.append(((non_svg, votes, vote_count, width), f"https://image.tmdb.org/t/p/w500{path}"))
    if not candidates:
        return None
    candidates.sort(key=lambda pair: pair[0], reverse=True)
    return candidates[0][1]


def resolve_logo_url(
    logos: list[dict] | None,
    *,
    title_language: str | None,
    metadata_language: str | None,
    anizp_logo: str | None,
    cinemeta_logo: str | None,
    metahub_logo: str | None,
) -> str | None:
    wanted = wanted_logo_language(title_language, metadata_language)
    is_japanese = (
        isinstance(title_language, str) and title_language.strip().lower() == "japanese"
    ) or wanted == "ja"
    if is_japanese:
        order = (pick_tmdb_logo(logos, "ja"), anizp_logo, cinemeta_logo, metahub_logo)
    else:
        order = (
            pick_tmdb_logo(logos, wanted),
            pick_tmdb_logo(logos, "en") if wanted != "en" else None,
            anizp_logo,
            cinemeta_logo,
            metahub_logo,
        )
    for cand in order:
        if isinstance(cand, str) and cand.strip():
            return cand.strip()
    return None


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


def read_tmdb_logos_cache(refs: set[str] | list[str]) -> dict[str, list[dict]]:
    """Read cached TMDB logos by ref ('tv:<id>' / 'movie:<id>'). Legacy docs without 'logos' miss."""
    keys = [ref for raw in (refs or ()) if (ref := _normalize_ref(raw))]
    if not keys:
        return {}
    keys = list(dict.fromkeys(keys))
    now = datetime.now(UTC)
    found: dict[str, list[dict]] = {}
    try:
        for doc in db.get_collection(COLLECTION).find({"_id": {"$in": keys}, "expires_at": {"$gt": now}}, {"logos": 1}):
            doc_id = doc.get("_id")
            if isinstance(doc_id, str) and "logos" in doc and isinstance(doc.get("logos"), list):
                found[doc_id] = doc["logos"]
    except Exception as exc:
        logger.warning("TMDB logos cache read failed: %s", type(exc).__name__)
    return found


async def _fetch(ref: str) -> dict[str, list[dict]]:
    norm_ref = _normalize_ref(ref)
    if not norm_ref:
        return {"backdrops": [], "logos": []}
    media, _, tmdb_id = norm_ref.partition(":")
    token, key = Config.TMDB_READ_TOKEN, Config.TMDB_API_KEY
    params = None if token else {"api_key": key}
    async with _slots:
        response = await get_client().get(
            f"https://api.themoviedb.org/3/{media}/{tmdb_id}/images",
            headers={"Authorization": f"Bearer {token}"} if token else {},
            params=params,
            timeout=10,
        )
    if response.status_code == 404:
        backdrops, logos, days = [], [], MISSING_DAYS
    else:
        response.raise_for_status()
        raw_payload = response.json()
        payload = raw_payload if isinstance(raw_payload, dict) else {}
        backdrops = _serialize_backdrops(payload)
        logos = _serialize_logos(payload)
        days = FOUND_DAYS if (backdrops or logos) else MISSING_DAYS
    await asyncio.to_thread(
        db.get_collection(COLLECTION).update_one,
        {"_id": norm_ref},
        {"$set": {"backdrops": backdrops, "logos": logos, "expires_at": datetime.now(UTC) + timedelta(days=days)}},
        upsert=True,
    )
    return {"backdrops": backdrops, "logos": logos}


def _start(ref: str) -> asyncio.Task:
    norm_ref = _normalize_ref(ref) or str(ref)
    task = _inflight.get(norm_ref)
    if task is None or task.done():
        task = asyncio.create_task(_fetch(norm_ref))
        _inflight[norm_ref] = task
        task.add_done_callback(lambda done: (_inflight.pop(norm_ref, None), done.cancelled() or done.exception()))
    return task


async def fetch_tmdb_tv_images(tmdb_id: str) -> list[dict]:
    if not has_credentials() or not tmdb_id:
        return []
    result = await _start(f"tv:{tmdb_id}")
    return result.get("backdrops") or []


async def bg_warm_tmdb_images(tmdb_refs: list[str]) -> None:
    if not has_credentials() or not tmdb_refs:
        return

    async def warm_one(raw_ref: str) -> None:
        norm_ref = _normalize_ref(raw_ref)
        if not norm_ref:
            return
        try:
            await _start(norm_ref)
        except Exception as exc:
            logger.debug("TMDB image warm skipped for %s: %s", norm_ref, type(exc).__name__)

    await asyncio.gather(*(warm_one(str(ref)) for ref in tmdb_refs), return_exceptions=True)

"""Imported custom catalogs: public AniList/MAL lists, AniList filtered searches, and MDBList."""

import datetime
import hashlib
import json
import random
import re
import secrets

from quart import request

from app.api import anilist as anilist_api
from app.api import mal as mal_api
from app.api import mdblist as mdblist_api
from app.lib.anilist_vocab import (
    ANILIST_FORMATS,
    ANILIST_GENRE_SET,
    ANILIST_SEASONS,
    ANILIST_SORTS,
    ANILIST_STATUSES,
    ANILIST_TAG_SET,
    ANILIST_USER_LIST_STATUSES,
    MAL_USER_LIST_STATUSES,
)
from app.lib.id_resolver import bulk_resolve_to_kitsu
from app.lib.log import get_logger
from app.routes.catalog.discovery.builder import map_mal_ranking_to_metas
from app.routes.catalog.formatting import format_catalog_metas_async, get_anilist_title, is_nsfw_meta
from app.routes.catalog.sorting import (
    apply_catalog_dub_filter,
    get_catalog_sorting,
    is_catalog_shuffle_enabled,
    resolve_title_lang,
    sort_watchlist_items,
)
from app.routes.utils import respond_with
from app.services.db import db

logger = get_logger("catalog")

CUSTOM_CATALOG_PREFIX = "anisync_custom_"
CUSTOM_CATALOG_KINDS = ("anilist_user", "mal_user", "anilist_search", "mdblist")
MAX_CUSTOM_CATALOGS = 20
MAX_CUSTOM_CATALOG_NAME = 60
CACHE_TTL_MINUTES = 30
STALE_RETENTION_HOURS = 24

_USERNAME_RE = re.compile(r"^[A-Za-z0-9_-]{2,20}$")
_SERVER_ID_RE = re.compile(r"^anisync_custom_[0-9a-f]{8}$")


def canonicalize_custom_params(kind: str, params: dict) -> dict:
    """Validate and canonicalize parameters for a custom catalog kind."""
    if kind not in CUSTOM_CATALOG_KINDS:
        raise ValueError("Choose a valid catalog type.")
    if not isinstance(params, dict):
        raise ValueError("Catalog parameters must be an object.")

    if kind == "anilist_user":
        username = str(params.get("username") or "").strip()
        if not _USERNAME_RE.match(username):
            raise ValueError("AniList usernames must be 2 to 20 letters, numbers, hyphens, or underscores.")
        list_val = str(params.get("list") or "CURRENT").strip()
        if list_val.startswith("custom:"):
            custom_name = list_val[len("custom:") :].strip()
            if not custom_name or len(custom_name) > 80:
                raise ValueError("Enter a custom list name (1 to 80 characters).")
            list_val = f"custom:{custom_name}"
        else:
            list_val = list_val.upper()
            if list_val not in ANILIST_USER_LIST_STATUSES:
                raise ValueError("Choose a valid AniList list status.")
        return {"list": list_val, "username": username}

    if kind == "mal_user":
        username = str(params.get("username") or "").strip()
        if not _USERNAME_RE.match(username):
            raise ValueError("MAL usernames must be 2 to 20 letters, numbers, hyphens, or underscores.")
        status = str(params.get("status") or "watching").strip().lower()
        if status and status not in MAL_USER_LIST_STATUSES:
            raise ValueError("Choose a valid MAL list status.")
        return {"status": status, "username": username}

    if kind == "anilist_search":
        genres_raw = params.get("genres") or []
        tags_raw = params.get("tags") or []
        formats_raw = params.get("format") or []
        if not isinstance(genres_raw, list) or not isinstance(tags_raw, list) or not isinstance(formats_raw, list):
            raise ValueError("Genres, tags, and formats must be lists.")
        genres = sorted({str(g).strip() for g in genres_raw if str(g).strip()})
        tags = sorted({str(t).strip() for t in tags_raw if str(t).strip()})
        formats = sorted({str(f).strip().upper() for f in formats_raw if str(f).strip()})

        if len(genres) > 3:
            raise ValueError("Pick at most 3 genres.")
        if len(tags) > 3:
            raise ValueError("Pick at most 3 tags.")
        unknown_genres = [g for g in genres if g not in ANILIST_GENRE_SET]
        if unknown_genres:
            raise ValueError(f"Unknown genre: {unknown_genres[0]}")
        unknown_tags = [t for t in tags if t not in ANILIST_TAG_SET]
        if unknown_tags:
            raise ValueError(f"Unknown tag: {unknown_tags[0]}")
        unknown_formats = [f for f in formats if f not in ANILIST_FORMATS]
        if unknown_formats:
            raise ValueError(f"Unknown format: {unknown_formats[0]}")

        status = str(params.get("status") or "").strip().upper()
        if status and status not in ANILIST_STATUSES:
            raise ValueError("Choose a valid airing status.")

        season = str(params.get("season") or "").strip().upper()
        if season and season not in ANILIST_SEASONS:
            raise ValueError("Choose a valid season.")

        def _opt_int(field: str, lo: int, hi: int) -> int | None:
            val = params.get(field)
            if val in (None, ""):
                return None
            try:
                num = int(val)
            except (TypeError, ValueError):
                raise ValueError(f"Invalid number for {field}.") from None
            if not (lo <= num <= hi):
                raise ValueError(f"{field} must be between {lo} and {hi}.")
            return num

        season_year = _opt_int("seasonYear", 1950, 2100)
        year_from = _opt_int("yearFrom", 1950, 2100)
        year_to = _opt_int("yearTo", 1950, 2100)
        if year_from and year_to and year_from > year_to:
            raise ValueError("Start year cannot be after end year.")
        min_score = _opt_int("minScore", 1, 100)

        sort_val = str(params.get("sort") or "POPULARITY_DESC").strip().upper()
        if sort_val not in ANILIST_SORTS:
            raise ValueError("Choose a valid sort order.")

        out: dict = {"sort": sort_val}
        if genres:
            out["genres"] = genres
        if tags:
            out["tags"] = tags
        if formats:
            out["format"] = formats
        if status:
            out["status"] = status
        if season:
            out["season"] = season
        if season_year is not None:
            out["seasonYear"] = season_year
        if year_from is not None:
            out["yearFrom"] = year_from
        if year_to is not None:
            out["yearTo"] = year_to
        if min_score is not None:
            out["minScore"] = min_score
        return out

    # mdblist
    raw_target = params.get("list_url") or params.get("target") or ""
    if not raw_target and params.get("list_id"):
        raw_target = str(params["list_id"])
    elif not raw_target and params.get("user") and params.get("list"):
        raw_target = f"{params['user']}/{params['list']}"
    parsed = mdblist_api.parse_mdblist_input(str(raw_target))
    return parsed


def custom_catalog_cache_key(kind: str, params: dict) -> str:
    canonical = canonicalize_custom_params(kind, params)
    payload = json.dumps({"kind": kind, "params": canonical}, sort_keys=True, separators=(",", ":"))
    return hashlib.sha1(payload.encode("utf-8")).hexdigest()


def validate_custom_catalogs_list(raw_entries: list, existing_entries: list | None = None) -> list[dict]:
    """Re-validate a submitted custom_catalogs list and generate server-side IDs for new entries."""
    if not isinstance(raw_entries, list):
        raise ValueError("Custom catalogs must be a list.")
    if len(raw_entries) > MAX_CUSTOM_CATALOGS:
        raise ValueError(f"You can add at most {MAX_CUSTOM_CATALOGS} imported catalogs.")

    existing_by_id = {
        str(entry["id"]): entry
        for entry in (existing_entries or [])
        if isinstance(entry, dict) and isinstance(entry.get("id"), str) and _SERVER_ID_RE.match(entry["id"])
    }
    used_ids: set[str] = set()
    validated: list[dict] = []
    now_iso = datetime.datetime.now(datetime.UTC).replace(microsecond=0).isoformat()

    for raw in raw_entries:
        if not isinstance(raw, dict):
            raise ValueError("Invalid catalog entry.")
        kind = str(raw.get("kind") or "").strip()
        name = str(raw.get("name") or "").strip()
        if not name:
            raise ValueError("Every imported catalog needs a name.")
        if len(name) > MAX_CUSTOM_CATALOG_NAME:
            raise ValueError(f"Catalog name must be {MAX_CUSTOM_CATALOG_NAME} characters or fewer.")
        params = canonicalize_custom_params(kind, raw.get("params") or {})

        submitted_id = str(raw.get("id") or "").strip()
        if submitted_id in existing_by_id and submitted_id not in used_ids:
            entry_id = submitted_id
            created_at = str(existing_by_id[submitted_id].get("created_at") or now_iso)
        else:
            entry_id = f"{CUSTOM_CATALOG_PREFIX}{secrets.token_hex(4)}"
            while entry_id in used_ids or entry_id in existing_by_id:
                entry_id = f"{CUSTOM_CATALOG_PREFIX}{secrets.token_hex(4)}"
            created_at = now_iso

        used_ids.add(entry_id)
        validated.append(
            {
                "id": entry_id,
                "kind": kind,
                "name": name,
                "params": params,
                "created_at": created_at,
            }
        )
    return validated


def map_mdblist_items_via_fribb(items: list[dict], fribb_col=None) -> tuple[list[dict], int, int]:
    """Map MDBList items via Fribb anime-lists collection.

    Returns (metas, matched_count, total_count). Each title maps to at most one anime entry (first match).
    """
    col = fribb_col if fribb_col is not None else db.fribb_mappings
    total = len(items)
    if not items:
        return [], 0, 0

    imdb_ids: set[str] = set()
    tmdb_vals: set = set()
    for item in items:
        imdb = str(item.get("imdb_id") or "").strip()
        if imdb:
            imdb_ids.add(imdb)
        tmdb = item.get("tmdb_id") or item.get("id")
        if tmdb is not None and str(tmdb).strip().isdigit():
            tmdb_vals.add(int(str(tmdb).strip()))
            tmdb_vals.add(str(tmdb).strip())

    by_imdb: dict[str, dict] = {}
    by_tmdb: dict[str, dict] = {}
    or_clauses = []
    if imdb_ids:
        or_clauses.append({"imdb_id": {"$in": list(imdb_ids)}})
    if tmdb_vals:
        or_clauses.append({"tmdb_id": {"$in": list(tmdb_vals)}})

    if or_clauses:
        try:
            for doc in col.find({"$or": or_clauses}):
                if not isinstance(doc, dict):
                    continue
                i_id = str(doc.get("imdb_id") or "").strip()
                t_id = str(doc.get("tmdb_id") or "").strip()
                # First entry wins for multi-season series
                if i_id and i_id not in by_imdb:
                    by_imdb[i_id] = doc
                if t_id and t_id not in by_tmdb:
                    by_tmdb[t_id] = doc
        except Exception as exc:
            logger.warning("Failed to query fribb_mappings for MDBList: %s", type(exc).__name__)

    metas: list[dict] = []
    seen_ids: set[str] = set()
    for item in items:
        imdb = str(item.get("imdb_id") or "").strip()
        tmdb = str(item.get("tmdb_id") or item.get("id") or "").strip()
        doc = (by_imdb.get(imdb) if imdb else None) or (by_tmdb.get(tmdb) if tmdb else None)
        if not doc:
            continue
        kitsu_id = str(doc.get("kitsu_id") or "").strip() or None
        mal_id = str(doc.get("mal_id") or "").strip() or None
        anilist_id = str(doc.get("anilist_id") or "").strip() or None
        if kitsu_id:
            stremio_id = f"kitsu:{kitsu_id}"
        elif mal_id:
            stremio_id = f"mal:{mal_id}"
        elif anilist_id:
            stremio_id = f"anilist:{anilist_id}"
        else:
            continue
        if stremio_id in seen_ids:
            continue
        seen_ids.add(stremio_id)

        mediatype = str(item.get("mediatype") or item.get("type") or "").lower()
        stremio_type = "movie" if mediatype == "movie" else "series"
        poster = str(item.get("poster") or "")
        year_raw = item.get("release_year") or item.get("year") or 0
        try:
            year = int(year_raw)
        except (TypeError, ValueError):
            year = 0
        metas.append(
            {
                "id": stremio_id,
                "type": stremio_type,
                "name": str(item.get("title") or "Unknown"),
                "poster": poster,
                "kitsu_id": kitsu_id,
                "mal_id": mal_id,
                "anilist_id": anilist_id,
                "imdb_id": imdb or None,
                "year": year,
                "score": 0,
                "episodes": 0,
                "genres": [],
            }
        )
    return metas, len(metas), total


async def _anilist_media_to_metas(media_items: list[dict]) -> list[dict]:
    al_ids = [str(m["id"]) for m in media_items if isinstance(m, dict) and m.get("id")]
    mal_ids = [str(m["idMal"]) for m in media_items if isinstance(m, dict) and m.get("idMal")]
    kitsu_map = await bulk_resolve_to_kitsu(mal_ids=mal_ids, anilist_ids=al_ids, skip_external=True)

    metas = []
    seen = set()
    for m in media_items:
        if not isinstance(m, dict) or not m.get("id"):
            continue
        al_id = str(m["id"])
        mal_id = str(m.get("idMal") or "")
        kitsu_id = kitsu_map.get(f"mal:{mal_id}") or kitsu_map.get(f"anilist:{al_id}")
        stremio_id = f"kitsu:{kitsu_id}" if kitsu_id else f"anilist:{al_id}"
        if stremio_id in seen:
            continue
        seen.add(stremio_id)

        title_obj = m.get("title") or {}
        canonical = title_obj.get("english") or title_obj.get("userPreferred") or title_obj.get("romaji") or "Unknown"
        cover = m.get("coverImage") or {}
        poster = cover.get("extraLarge") or cover.get("large") or cover.get("medium") or ""
        fmt = (m.get("format") or "tv").lower()
        stremio_type = "movie" if fmt == "movie" or (m.get("episodes") or 0) == 1 else "series"
        raw_desc = m.get("description") or ""
        clean_desc = re.sub(r"<[^>]+>", "", raw_desc)
        clean_desc = clean_desc[:200] + "..." if len(clean_desc) > 200 else clean_desc

        metas.append(
            {
                "id": stremio_id,
                "type": stremio_type,
                "name": canonical,
                "title_obj": title_obj,
                "poster": poster,
                "background": m.get("bannerImage"),
                "kitsu_id": kitsu_id,
                "mal_id": mal_id or None,
                "anilist_id": al_id,
                "isAdult": bool(m.get("isAdult")),
                "genres": m.get("genres") or [],
                "description": clean_desc,
                "score": round((m.get("averageScore") or 0) / 10, 1),
                "episodes": int(m.get("episodes") or 0),
                "year": int((m.get("startDate") or {}).get("year") or m.get("seasonYear") or 0),
                "airing_at": (m.get("nextAiringEpisode") or {}).get("airingAt"),
            }
        )
    return metas


async def fetch_custom_catalog_items(
    kind: str,
    params: dict,
    *,
    mdblist_api_key: str = "",
    bypass_cache: bool = False,
) -> tuple[list[dict], int, int]:
    """Fetch (or read from 30m shared cache) raw metas for an imported catalog.

    Returns (metas, matched_count, total_count). On upstream error, serves stale cache if present.
    """
    canonical = canonicalize_custom_params(kind, params)
    cache_key = custom_catalog_cache_key(kind, canonical)
    now = datetime.datetime.now(datetime.UTC).replace(tzinfo=None)
    cache_col = db.get_collection("custom_catalog_cache")

    cached = None
    try:
        cached = cache_col.find_one({"cache_key": cache_key})
        if (
            not bypass_cache
            and cached
            and cached.get("expires_at")
            and cached["expires_at"] > now
            and isinstance(cached.get("metas"), list)
        ):
            metas = cached["metas"]
            return metas, int(cached.get("matched_count", len(metas))), int(cached.get("total_count", len(metas)))
    except Exception as exc:
        logger.warning("Failed to read custom_catalog_cache: %s", type(exc).__name__)
        cached = None

    try:
        if kind == "anilist_user":
            entries = await anilist_api.get_public_user_list(canonical["username"], canonical["list"])
            media_items = [e["media"] for e in entries if isinstance(e, dict) and isinstance(e.get("media"), dict)]
            metas = await _anilist_media_to_metas(media_items)
            matched, total = len(metas), len(metas)
        elif kind == "mal_user":
            rows = await mal_api.get_public_user_animelist(canonical["username"], status=canonical.get("status") or None)
            mal_ids = [
                str((r.get("node") or r).get("id"))
                for r in rows
                if isinstance(r, dict) and (r.get("node") or r).get("id")
            ]
            kitsu_map = await bulk_resolve_to_kitsu(mal_ids=mal_ids, skip_external=True)
            metas = map_mal_ranking_to_metas(rows, kitsu_map)
            matched, total = len(metas), len(metas)
        elif kind == "anilist_search":
            media_items = await anilist_api.search_anime_filtered(canonical, max_items=100)
            metas = await _anilist_media_to_metas(media_items)
            matched, total = len(metas), len(metas)
        elif kind == "mdblist":
            raw_items = await mdblist_api.fetch_mdblist_items(mdblist_api_key, canonical)
            metas, matched, total = map_mdblist_items_via_fribb(raw_items)
        else:
            raise ValueError("Unsupported catalog kind.")

        try:
            cache_col.update_one(
                {"cache_key": cache_key},
                {
                    "$set": {
                        "cache_key": cache_key,
                        "kind": kind,
                        "metas": metas,
                        "matched_count": matched,
                        "total_count": total,
                        "fetched_at": now,
                        "expires_at": now + datetime.timedelta(minutes=CACHE_TTL_MINUTES),
                        "purge_at": now + datetime.timedelta(hours=STALE_RETENTION_HOURS),
                    }
                },
                upsert=True,
            )
        except Exception as exc:
            logger.warning("Failed to write custom_catalog_cache: %s", type(exc).__name__)
        return metas, matched, total
    except Exception:
        if not bypass_cache and cached and isinstance(cached.get("metas"), list):
            metas = cached["metas"]
            return metas, int(cached.get("matched_count", len(metas))), int(cached.get("total_count", len(metas)))
        raise


def _localize_meta_titles(metas: list[dict], title_lang: str) -> list[dict]:
    localized = []
    for meta in metas:
        m = dict(meta)
        title_obj = m.get("title_obj")
        if isinstance(title_obj, dict) and title_obj:
            m["name"] = get_anilist_title(title_obj, title_lang)
        localized.append(m)
    return localized


async def handle_custom_catalog(user, user_id, catalog_type, catalog_id, filters, extras=""):
    entries = user.get("custom_catalogs") or []
    entry = next((e for e in entries if isinstance(e, dict) and e.get("id") == catalog_id), None)
    if not entry:
        return await respond_with({"metas": []})

    try:
        offset = max(0, int(filters.get("skip", 0)))
    except (TypeError, ValueError):
        offset = 0
    try:
        limit_val = request.args.get("limit") or filters.get("limit")
        page_limit = max(1, min(100, int(limit_val))) if limit_val else 40
    except (TypeError, ValueError):
        page_limit = 40

    try:
        metas, _, _ = await fetch_custom_catalog_items(
            entry["kind"],
            entry.get("params") or {},
            mdblist_api_key=user.get("mdblist_api_key") or "",
        )
    except Exception as exc:
        logger.warning("Imported catalog load failed (%s): %s", entry.get("kind"), type(exc).__name__)
        return await respond_with({"metas": []})

    title_lang = resolve_title_lang(user)
    metas = _localize_meta_titles(metas, title_lang)

    if user.get("hide_nsfw", True):
        metas = [m for m in metas if not is_nsfw_meta(m)]

    metas = await apply_catalog_dub_filter(metas, user, catalog_id)

    custom_sort, sort_by, sort_order = get_catalog_sorting(user, catalog_id, "discovery", url_filters=filters)
    if is_catalog_shuffle_enabled(user, catalog_id):
        metas = list(metas)
        random.shuffle(metas)
    elif custom_sort and sort_by != "default":
        metas = sort_watchlist_items(metas, sort_by, sort_order, "discovery", title_lang=title_lang)

    paged = metas[offset : offset + page_limit]
    formatted = await format_catalog_metas_async(paged, user, catalog_type, catalog_id)
    return await respond_with({"metas": formatted}, max_age=300, stale_while_revalidate=600)


async def preview_custom_catalog(user: dict, payload: dict) -> tuple[dict, int]:
    """Validate and preview an imported catalog for the configure modal."""
    if user.get("is_guest"):
        return {"ok": False, "error": "Sign in to add imported catalogs."}, 403
    if not isinstance(payload, dict):
        return {"ok": False, "error": "Invalid preview request."}, 400

    kind = str(payload.get("kind") or "").strip()
    raw_params = payload.get("params") or {}
    try:
        canonical = canonicalize_custom_params(kind, raw_params)
    except ValueError as exc:
        return {"ok": False, "error": str(exc)}, 400

    api_key = str(payload.get("mdblist_api_key") or user.get("mdblist_api_key") or "").strip()
    try:
        metas, matched, total = await fetch_custom_catalog_items(
            kind, canonical, mdblist_api_key=api_key, bypass_cache=False
        )
    except (anilist_api.AnilistAPIError, mal_api.MalPublicListError, mdblist_api.MdbListError, ValueError) as exc:
        return {"ok": False, "error": str(exc)}, 400
    except Exception:
        return {"ok": False, "error": "Could not load that catalog right now. Please try again."}, 502

    if user.get("hide_nsfw", True):
        visible = [m for m in metas if not is_nsfw_meta(m)]
    else:
        visible = list(metas)

    posters = []
    for m in visible:
        p = m.get("poster")
        if isinstance(p, str) and p.startswith("https://") and p not in posters:
            posters.append(p)
        if len(posters) >= 8:
            break

    if kind == "mdblist":
        message = f"{matched} of {total} titles are anime and were added"
    elif len(visible) == 0:
        message = "No matching anime titles found."
    else:
        message = f"Found {len(visible)} anime titles."

    return {
        "ok": True,
        "posters": posters,
        "count": len(visible),
        "matched": matched,
        "total": total,
        "message": message,
        "params": canonical,
    }, 200

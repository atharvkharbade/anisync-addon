"""Imported custom catalogs: public AniList/MAL lists, AniList filtered searches, and MDBList."""

import asyncio
import datetime
import hashlib
import json
import re
import secrets

import httpx
from quart import request

from app.lib.anilist_covers import stable_image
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
from app.routes.catalog.formatting import (
    filter_adult_catalog_metas,
    format_catalog_metas_async,
    get_anilist_title,
)
from app.routes.catalog.sorting import (
    apply_catalog_dub_filter,
    apply_content_filters,
    get_catalog_sorting,
    is_catalog_shuffle_enabled,
    resolve_title_lang,
    shuffle_catalog_items,
    sort_watchlist_items,
)
from app.routes.catalog.sorting.content_filters import anilist_start_date, anilist_tags
from app.routes.utils import respond_with
from app.services.db import db
from app.services.tmdb import normalize_content_region
from app.services.tmdb_streaming import (
    DISCOVER_MAX_TITLES,
    discover_tmdb_streaming_titles,
    enrich_tmdb_metas_with_anilist,
    get_tmdb_watch_providers,
    has_tmdb_credentials,
)

logger = get_logger("catalog")

CUSTOM_CATALOG_PREFIX = "anisync_custom_"
CUSTOM_CATALOG_KINDS = ("anilist_user", "mal_user", "anilist_search", "mdblist", "tmdb_streaming")
MAX_CUSTOM_CATALOGS = 20
MAX_CUSTOM_CATALOG_NAME = 60
CACHE_TTL_MINUTES = 30
STALE_RETENTION_HOURS = 24

_USERNAME_RE = re.compile(r"^[A-Za-z0-9_-]{2,20}$")
_SERVER_ID_RE = re.compile(r"^anisync_custom_[0-9a-f]{8}$")
_PREVIEW_LOAD_ERROR = "Could not load that catalog right now. Please try again."


def _text(value, default=""):
    if value is None or value == "":
        return default
    if not isinstance(value, str) or len(value) > 1024 or re.search(r"[\ud800-\udfff]", value):
        raise ValueError("Invalid catalog parameters.")
    return value.strip()


def validate_mdblist_key(key) -> str:
    if not isinstance(key, str) or not re.fullmatch(r"[!-~]{0,256}", key.strip()):
        raise ValueError("Enter a valid MDBList API key.")
    return key.strip()


def canonicalize_custom_params(kind: str, params: dict) -> dict:
    """Validate and canonicalize parameters for a custom catalog kind."""
    if kind not in CUSTOM_CATALOG_KINDS:
        raise ValueError("Choose a valid catalog type.")
    if not isinstance(params, dict):
        raise ValueError("Catalog parameters must be an object.")

    if kind == "anilist_user":
        username = _text(params.get("username"))
        if not _USERNAME_RE.match(username):
            raise ValueError("AniList usernames must be 2 to 20 letters, numbers, hyphens, or underscores.")
        list_val = _text(params.get("list"), "CURRENT")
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
        username = _text(params.get("username"))
        if not _USERNAME_RE.match(username):
            raise ValueError("MAL usernames must be 2 to 20 letters, numbers, hyphens, or underscores.")
        status = _text(params.get("status"), "watching").lower()
        if status and status not in MAL_USER_LIST_STATUSES:
            raise ValueError("Choose a valid MAL list status.")
        return {"status": status, "username": username}

    if kind == "anilist_search":
        genres_raw = params.get("genres", [])
        tags_raw = params.get("tags", [])
        formats_raw = params.get("format", [])
        if any(not isinstance(values, list) for values in (genres_raw, tags_raw, formats_raw)):
            raise ValueError("Genres, tags, and formats must be lists.")
        if len(genres_raw) > 3:
            raise ValueError("Pick at most 3 genres.")
        if len(tags_raw) > 3:
            raise ValueError("Pick at most 3 tags.")
        if len(formats_raw) > len(ANILIST_FORMATS):
            raise ValueError("Invalid catalog parameters.")
        genres = sorted({_text(g) for g in genres_raw})
        tags = sorted({_text(t) for t in tags_raw})
        formats = sorted({_text(f).upper() for f in formats_raw})
        unknown_genres = [g for g in genres if g not in ANILIST_GENRE_SET]
        if unknown_genres:
            raise ValueError(f"Unknown genre: {unknown_genres[0]}")
        unknown_tags = [t for t in tags if t not in ANILIST_TAG_SET]
        if unknown_tags:
            raise ValueError(f"Unknown tag: {unknown_tags[0]}")
        unknown_formats = [f for f in formats if f not in ANILIST_FORMATS]
        if unknown_formats:
            raise ValueError(f"Unknown format: {unknown_formats[0]}")

        status = _text(params.get("status")).upper()
        if status and status not in ANILIST_STATUSES:
            raise ValueError("Choose a valid airing status.")

        season = _text(params.get("season")).upper()
        if season and season not in ANILIST_SEASONS:
            raise ValueError("Choose a valid season.")

        def _opt_int(field: str, lo: int, hi: int) -> int | None:
            val = params.get(field)
            if val in (None, ""):
                return None
            if type(val) is not int and (not isinstance(val, str) or not re.fullmatch(r"[0-9]{1,4}", val)):
                raise ValueError(f"Invalid number for {field}.")
            num = int(val)
            if not (lo <= num <= hi):
                raise ValueError(f"{field} must be between {lo} and {hi}.")
            return num

        season_year = _opt_int("seasonYear", 1950, 2100)
        year_from = _opt_int("yearFrom", 1950, 2100)
        year_to = _opt_int("yearTo", 1950, 2100)
        if year_from and year_to and year_from > year_to:
            raise ValueError("Start year cannot be after end year.")
        for range_field in ("startedLastDays", "startingNextDays"):
            if range_field in params and params.get(range_field) in (None, ""):
                raise ValueError("Enter a number of days from 1 to 365.")
        started_last_days = _opt_int("startedLastDays", 1, 365)
        starting_next_days = _opt_int("startingNextDays", 1, 365)
        if started_last_days is not None and starting_next_days is not None:
            raise ValueError("Choose either started in the last days or starting in the next days, not both.")
        has_relative_range = started_last_days is not None or starting_next_days is not None
        if has_relative_range and (season or season_year is not None or year_from is not None or year_to is not None):
            raise ValueError("Use either a date range or a season/year, not both.")
        min_score = _opt_int("minScore", 1, 100)

        sort_val = _text(params.get("sort"), "POPULARITY_DESC").upper()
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
        if started_last_days is not None:
            out["startedLastDays"] = started_last_days
        if starting_next_days is not None:
            out["startingNextDays"] = starting_next_days
        if min_score is not None:
            out["minScore"] = min_score
        return out

    if kind == "tmdb_streaming":
        raw_pid = params.get("provider_id")
        if type(raw_pid) is not int and (not isinstance(raw_pid, str) or not re.fullmatch(r"[0-9]{1,8}", raw_pid)):
            raise ValueError("Choose a streaming service available in your region.")
        provider_id = int(raw_pid)
        if provider_id <= 0:
            raise ValueError("Choose a streaming service available in your region.")
        media = _text(params.get("media"), "series").lower()
        if media not in ("series", "movie", "both"):
            raise ValueError("Media type must be series, movie, or both.")
        return {"media": media, "provider_id": provider_id}

    # mdblist
    raw_target = _text(params.get("list_url")) or _text(params.get("target"))
    if not raw_target and params.get("list_id"):
        list_id = params["list_id"]
        raw_target = str(list_id) if type(list_id) is int and 0 < list_id < 10**12 else _text(list_id)
    elif not raw_target and params.get("user") and params.get("list"):
        raw_target = f"{_text(params['user'])}/{_text(params['list'])}"
    parsed = mdblist_api.parse_mdblist_input(raw_target)
    return parsed


def _has_relative_date_range(params: dict | None) -> bool:
    return bool(
        isinstance(params, dict) and ("startedLastDays" in params or "startingNextDays" in params)
    )


def custom_catalog_cache_key(kind: str, params: dict, *, utc_date: datetime.date | None = None) -> str:
    canonical = canonicalize_custom_params(kind, params)
    key_obj: dict = {"kind": kind, "params": canonical}
    if kind == "anilist_search" and _has_relative_date_range(canonical):
        as_of = utc_date or datetime.datetime.now(datetime.UTC).date()
        key_obj["utc_date"] = as_of.isoformat()
    payload = json.dumps(key_obj, sort_keys=True, separators=(",", ":"))
    return hashlib.sha1(payload.encode("utf-8")).hexdigest()


def mdblist_key_digest(key: str) -> str:
    return hashlib.sha256(key.encode("utf-8")).hexdigest()


def evict_mdblist_key_cache(owner_uid: str, key: str) -> None:
    try:
        db.get_collection("custom_catalog_cache").delete_many({
            "owner_uid": owner_uid, "key_digest": mdblist_key_digest(key),
        })
    except Exception as exc:
        logger.warning("Failed to evict MDBList key cache: %s", type(exc).__name__)


def _upstream_status(error: Exception) -> int | None:
    if isinstance(error, httpx.HTTPStatusError):
        return error.response.status_code
    return getattr(error, "status", None)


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
    submitted_ids: set[str] = set()
    validated: list[dict] = []
    now_iso = datetime.datetime.now(datetime.UTC).replace(microsecond=0).isoformat()

    for raw in raw_entries:
        if not isinstance(raw, dict):
            raise ValueError("Invalid catalog entry.")
        kind = _text(raw.get("kind"))
        name = _text(raw.get("name"))
        if not name:
            raise ValueError("Every imported catalog needs a name.")
        if len(name) > MAX_CUSTOM_CATALOG_NAME:
            raise ValueError(f"Catalog name must be {MAX_CUSTOM_CATALOG_NAME} characters or fewer.")
        params = canonicalize_custom_params(kind, raw.get("params", {}))

        submitted_id = _text(raw.get("id"))
        if submitted_id:
            if submitted_id in submitted_ids:
                raise ValueError("Invalid catalog entry.")
            submitted_ids.add(submitted_id)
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


async def validate_custom_catalog_changes(uid, existing, updated, old_key, key, *, content_region: str | None = None) -> None:
    previous = {entry["id"]: entry for entry in existing}
    checked = set()
    region = normalize_content_region(content_region) if content_region else None
    for entry in updated:
        kind, params = entry["kind"], entry["params"]
        prior = previous.get(entry["id"], {})
        if prior.get("kind") == kind and prior.get("params") == params:
            continue
        target = custom_catalog_cache_key(kind, params)
        if target in checked:
            continue
        try:
            await fetch_custom_catalog_items(
                kind, params, owner_uid=uid, mdblist_api_key=key if kind == "mdblist" else "",
                use_cache=kind != "mdblist" or key == old_key, allow_stale=False,
                content_region=region, validate_provider=True,
            )
        except (anilist_api.AnilistAPIError, mal_api.MalPublicListError, mdblist_api.MdbListError, ValueError) as exc:
            raise ValueError(str(exc)) from None
        except Exception:
            raise ValueError(_PREVIEW_LOAD_ERROR) from None
        checked.add(target)


def map_mdblist_items_via_fribb(items: list[dict], fribb_col=None) -> tuple[list[dict], int, int]:
    """Map MDBList items via Fribb anime-lists collection.

    Returns (metas, matched_count, total_count). Each title maps to at most one anime entry (first match).
    """
    col = fribb_col if fribb_col is not None else db.fribb_mappings
    total = len(items)
    if not items:
        return [], 0, 0

    imdb_ids: set[str] = set()
    tmdb_vals: dict[str, set] = {"tmdb_movie_id": set(), "tmdb_tv_id": set()}

    def item_ids(item):
        ids = item.get("ids") if isinstance(item.get("ids"), dict) else {}
        imdb = str(item.get("imdb_id") or ids.get("imdb") or "").strip()
        tmdb = str(item.get("tmdb_id") or ids.get("tmdb") or item.get("id") or "").strip()
        media_type = str(item.get("mediatype") or item.get("type") or "").lower()
        return imdb, tmdb, media_type

    def tmdb_field(media_type):
        return {"movie": "tmdb_movie_id", "show": "tmdb_tv_id", "tv": "tmdb_tv_id", "series": "tmdb_tv_id"}.get(media_type)

    def first_season(doc):
        # Fribb maps several seasons to the parent title. Prefer the earliest listed tracker ID.
        def numeric(field):
            value = str(doc.get(field) or "")
            return int(value) if value.isascii() and value.isdigit() and len(value) <= 12 else float("inf")
        return tuple(numeric(field) for field in ("mal_id", "anilist_id", "kitsu_id"))

    for item in items:
        imdb, tmdb, media_type = item_ids(item)
        if imdb:
            imdb_ids.add(imdb)
        field = tmdb_field(media_type)
        if field and re.fullmatch(r"[0-9]{1,12}", tmdb):
            tmdb_vals[field].update((tmdb, int(tmdb)))

    by_imdb: dict[str, dict] = {}
    by_tmdb: dict[tuple[str, str], dict] = {}
    or_clauses = []
    if imdb_ids:
        or_clauses.append({"imdb_id": {"$in": list(imdb_ids)}})
    or_clauses.extend({field: {"$in": list(ids)}} for field, ids in tmdb_vals.items() if ids)

    if or_clauses:
        try:
            docs = sorted(
                (doc for doc in col.find({"$or": or_clauses}) if isinstance(doc, dict)), key=first_season,
            )
            for doc in docs:
                i_id = str(doc.get("imdb_id") or "").strip()
                if i_id:
                    by_imdb.setdefault(i_id, doc)
                for field in tmdb_vals:
                    t_id = str(doc.get(field) or "").strip()
                    if t_id:
                        by_tmdb.setdefault((field, t_id), doc)
        except Exception as exc:
            logger.warning("Failed to query fribb_mappings for MDBList: %s", type(exc).__name__)
            raise

    metas: list[dict] = []
    seen_ids: set[str] = set()
    for item in items:
        imdb, tmdb, mediatype = item_ids(item)
        field = tmdb_field(mediatype)
        doc = by_imdb.get(imdb) or (by_tmdb.get((field, tmdb)) if field else None)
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

        stremio_type = "movie" if mediatype == "movie" else "series"
        poster = item.get("poster")
        poster = poster if isinstance(poster, str) and poster.startswith("https://") else ""
        year_raw = item.get("release_year") or item.get("year") or 0
        try:
            year = int(year_raw)
        except (TypeError, ValueError, OverflowError):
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
                "isAdult": item.get("adult") in (True, 1, "1", "true"),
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
                "status": m.get("status"),
                "start_date": anilist_start_date(m.get("startDate")),
                "tags": anilist_tags(m.get("tags")),
                "description": clean_desc,
                "score": round((m.get("averageScore") or 0) / 10, 1),
                "episodes": int(m.get("episodes") or 0),
                "year": int((m.get("startDate") or {}).get("year") or m.get("seasonYear") or 0),
                "airing_at": (m.get("nextAiringEpisode") or {}).get("airingAt"),
            }
        )
    return metas


async def _fetch_tmdb_streaming_items(
    canonical: dict,
    *,
    content_region: str | None = None,
    validate_provider: bool = False,
    enrichment_state: dict | None = None,
) -> tuple[list[dict], int, int]:
    """Fetch TMDB streaming anime catalog, drop non-Kitsu mappings, and enrich via AniList batches."""
    if not has_tmdb_credentials():
        if validate_provider:
            raise ValueError("Choose a streaming service available in your region.")
        return [], 0, 0

    region = normalize_content_region(content_region)
    media = canonical["media"]
    provider_id = canonical["provider_id"]
    providers = await get_tmdb_watch_providers(media, region)
    available_ids = {p.get("provider_id") for p in providers if isinstance(p, dict)}
    if provider_id not in available_ids:
        if validate_provider:
            raise ValueError("Choose a streaming service available in your region.")
        return [], 0, 0

    raw_items = await discover_tmdb_streaming_titles(provider_id, media, region)
    mapped, _, total = map_mdblist_items_via_fribb(raw_items)
    seen_kitsu: set[str] = set()
    kitsu_only = []
    for m in mapped:
        if not isinstance(m, dict) or not m.get("kitsu_id"):
            continue
        kid = str(m["kitsu_id"])
        if kid in seen_kitsu:
            continue
        seen_kitsu.add(kid)
        kitsu_only.append(m)
        if len(kitsu_only) >= DISCOVER_MAX_TITLES:
            break
    enriched, used_stale, fatal_incomplete = await enrich_tmdb_metas_with_anilist(kitsu_only)
    if enrichment_state is not None and (used_stale or fatal_incomplete):
        enrichment_state["no_store"] = True
        enrichment_state["incomplete"] = fatal_incomplete
    if fatal_incomplete:
        return [], 0, total
    return enriched, len(enriched), total


async def fetch_custom_catalog_items(
    kind: str,
    params: dict,
    *,
    mdblist_api_key: str = "",
    bypass_cache: bool = False,
    owner_uid: str | None = None,
    allow_stale: bool = True,
    use_cache: bool = True,
    content_region: str | None = None,
    validate_provider: bool = False,
    enrichment_state: dict | None = None,
    as_of_date: datetime.date | None = None,
) -> tuple[list[dict], int, int]:
    """Read or refresh raw catalog metas, with credentialed results scoped to their owner."""
    canonical = canonicalize_custom_params(kind, params)
    if kind == "tmdb_streaming":
        return await _fetch_tmdb_streaming_items(
            canonical,
            content_region=content_region,
            validate_provider=validate_provider,
            enrichment_state=enrichment_state,
        )
    now = datetime.datetime.now(datetime.UTC).replace(tzinfo=None)
    uses_relative = kind == "anilist_search" and _has_relative_date_range(canonical)
    query_date = (as_of_date or now.date()) if uses_relative else None
    cache_key = custom_catalog_cache_key(kind, canonical, utc_date=query_date)
    scope = {}
    if kind == "mdblist":
        if not mdblist_api_key:
            raise mdblist_api.MdbListError("An MDBList API key is required.", status=401)
        use_cache = use_cache and bool(owner_uid)
        if use_cache:
            digest = mdblist_key_digest(mdblist_api_key)
            scope = {"owner_uid": owner_uid, "key_digest": digest}
            cache_key = f"{owner_uid}:{digest}:{cache_key}"
    query = {"cache_key": cache_key, **scope}
    cache_col = db.get_collection("custom_catalog_cache")

    cached = None
    try:
        cached = cache_col.find_one(query) if use_cache else None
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
            metas = map_mal_ranking_to_metas(rows, kitsu_map, keep_unmapped=True)
            matched, total = len(metas), len(metas)
        elif kind == "anilist_search":
            media_items = await anilist_api.search_anime_filtered(canonical, max_items=100, as_of_date=query_date)
            metas = await _anilist_media_to_metas(media_items)
            matched, total = len(metas), len(metas)
        elif kind == "mdblist":
            raw_items, total = await mdblist_api.fetch_mdblist_items(mdblist_api_key, canonical)
            metas, matched, _ = map_mdblist_items_via_fribb(raw_items)
        else:
            raise ValueError("Unsupported catalog kind.")

        try:
            if not use_cache:
                return metas, matched, total
            owners = db.get_collection("users")
            owner_key = {"uid": owner_uid, "mdblist_api_key": mdblist_api_key}
            if scope and not owners.find_one(owner_key, {"_id": 1}):
                return metas, matched, total
            cache_col.update_one(
                query,
                {
                    "$set": {
                        **query,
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
            if scope and not owners.find_one(owner_key, {"_id": 1}):
                cache_col.delete_one(query)
        except Exception as exc:
            logger.warning("Failed to write custom_catalog_cache: %s", type(exc).__name__)
        return metas, matched, total
    except Exception as error:
        status = _upstream_status(error)
        if use_cache and (status in (401, 403, 404) or isinstance(
            error, (anilist_api.AnilistAPIError, anilist_api.AnilistTokenInvalidError)
        )):
            try:
                cache_col.delete_one(query)
            except Exception as exc:
                logger.warning("Failed to remove inaccessible custom catalog cache: %s", type(exc).__name__)
        temporary = isinstance(error, (TimeoutError, httpx.TimeoutException)) or status == 429 or (
            status is not None and 500 <= status < 600
        )
        if (
            allow_stale and temporary and not bypass_cache and cached and isinstance(cached.get("metas"), list)
            and (cached.get("purge_at") is None or cached["purge_at"] > now)
        ):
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


PREVIEW_POSTER_LIMIT = 10


async def _mdblist_preview_posters(metas: list[dict], hide_adult: bool) -> list[str]:
    from app.routes.catalog.formatting import is_nsfw_meta
    from app.routes.meta.fetchers import fetch_kitsu_meta

    async def resolve(meta):
        if meta.get("poster"):
            return meta["poster"]
        if meta.get("kitsu_id"):
            data = await fetch_kitsu_meta(meta["kitsu_id"], allow_nsfw=not hide_adult)
            attributes = ((data or {}).get("data") or {}).get("attributes") or {}
            if hide_adult and is_nsfw_meta(attributes):
                return ""
            posters = attributes.get("posterImage") or {}
            return stable_image(posters, "large", "original", "medium")
        return ""

    try:
        async with asyncio.timeout(5):
            return await asyncio.gather(*(resolve(meta) for meta in metas[:PREVIEW_POSTER_LIMIT]))
    except Exception:
        return [meta.get("poster") or "" for meta in metas[:PREVIEW_POSTER_LIMIT]]


async def handle_custom_catalog(user, user_id, catalog_type, catalog_id, filters, extras=""):
    entries = user.get("custom_catalogs") or []
    entry = next((e for e in entries if isinstance(e, dict) and e.get("id") == catalog_id), None)
    if not entry:
        return await respond_with({"metas": []})

    pending = {}
    enrichment_state = {}
    request_now = datetime.datetime.now(datetime.UTC)
    request_date = request_now.date()
    uses_relative = entry.get("kind") == "anilist_search" and _has_relative_date_range(entry.get("params"))

    async def respond(metas):
        if entry["kind"] == "mdblist" or enrichment_state.get("no_store"):
            response = await respond_with({"metas": metas})
            response.headers["Cache-Control"] = "private, no-store"
            return response
        if not (metas or pending):
            return await respond_with({"metas": metas})
        max_age, stale = 300, 600
        if uses_relative:
            # Measure the remaining lifetime when sending, not when the request started:
            # the fetch can run past midnight and the list would then be yesterday's window.
            send_now = datetime.datetime.now(datetime.UTC)
            if send_now.date() != request_date:
                response = await respond_with({"metas": metas})
                response.headers["Cache-Control"] = "private, no-store"
                return response
            next_midnight = datetime.datetime.combine(
                request_date + datetime.timedelta(days=1),
                datetime.time.min,
                tzinfo=datetime.UTC,
            )
            seconds_left = max(0, int((next_midnight - send_now).total_seconds()))
            max_age = min(300, seconds_left)
            stale = min(600, max(0, seconds_left - max_age))
        return await respond_with({"metas": metas}, max_age=max_age, stale_while_revalidate=stale)

    try:
        offset = max(0, int(filters.get("skip", 0)))
    except (TypeError, ValueError):
        offset = 0
    try:
        limit_val = request.args.get("limit") or filters.get("limit")
        page_limit = max(1, min(100, int(limit_val))) if limit_val else 40
    except (TypeError, ValueError):
        page_limit = 40

    region = normalize_content_region(user.get("content_region"))
    try:
        metas, _, _ = await fetch_custom_catalog_items(
            entry["kind"],
            entry.get("params") or {},
            mdblist_api_key=user.get("mdblist_api_key") or "",
            owner_uid=str(user_id),
            content_region=region,
            enrichment_state=enrichment_state,
            as_of_date=request_date if uses_relative else None,
        )
    except Exception as exc:
        logger.warning("Imported catalog load failed (%s): %s", entry.get("kind"), type(exc).__name__)
        return await respond([])

    title_lang = resolve_title_lang(user)
    metas = _localize_meta_titles(metas, title_lang)

    if user.get("hide_nsfw", True):
        metas = filter_adult_catalog_metas(metas)

    metas = await apply_catalog_dub_filter(metas, user, catalog_id)
    metas = await apply_content_filters(metas, user, catalog_id, context="catalog", pending=pending)

    custom_sort, sort_by, sort_order = get_catalog_sorting(user, catalog_id, "discovery", url_filters=filters)
    if is_catalog_shuffle_enabled(user, catalog_id):
        metas = shuffle_catalog_items(metas, user_id, catalog_id, lambda meta: meta["id"])
    elif custom_sort and sort_by != "default":
        metas = sort_watchlist_items(metas, sort_by, sort_order, "discovery", title_lang=title_lang)

    paged = metas[offset : offset + page_limit]
    formatted = await format_catalog_metas_async(paged, user, catalog_type, catalog_id)
    return await respond(formatted)


async def preview_custom_catalog(user: dict, payload: dict) -> tuple[dict, int]:
    """Validate and preview an imported catalog for the configure modal."""
    if user.get("is_guest"):
        return {"ok": False, "error": "Sign in to add imported catalogs."}, 403
    if not isinstance(payload, dict):
        return {"ok": False, "error": "Invalid preview request."}, 400

    try:
        kind = _text(payload.get("kind"))
        raw_params = payload.get("params", {})
        canonical = canonicalize_custom_params(kind, raw_params)
    except ValueError as exc:
        return {"ok": False, "error": str(exc)}, 400

    draft_region = normalize_content_region(payload.get("content_region") or user.get("content_region"))
    enrichment_state = {}
    try:
        stored_key = user.get("mdblist_api_key") or ""
        api_key = ""
        if kind == "mdblist":
            api_key = validate_mdblist_key(payload.get("mdblist_api_key", "")) or stored_key
        metas, matched, total = await fetch_custom_catalog_items(
            kind, canonical, mdblist_api_key=api_key, owner_uid=str(user["uid"]),
            use_cache=kind != "mdblist" or api_key == stored_key,
            content_region=draft_region,
            validate_provider=True,
            enrichment_state=enrichment_state,
        )
    except (anilist_api.AnilistAPIError, mal_api.MalPublicListError, mdblist_api.MdbListError, ValueError) as exc:
        return {"ok": False, "error": str(exc)}, 400
    except Exception:
        return {"ok": False, "error": _PREVIEW_LOAD_ERROR}, 502

    if enrichment_state.get("incomplete"):
        return {"ok": False, "error": _PREVIEW_LOAD_ERROR}, 502

    preview_user = {**user, "content_region": draft_region}
    if preview_user.get("hide_nsfw", True):
        visible = filter_adult_catalog_metas(metas)
    else:
        visible = list(metas)
    catalog_id = payload.get("catalog_id")
    include_metas = bool(payload.get("include_metas"))
    if include_metas and _text(payload.get("audio")).lower() == "dubbed":
        from app.services.dub_service import filter_dubbed

        dub_lang = _text(payload.get("dub_language") or preview_user.get("dub_language") or "english").lower() or "english"
        visible = await filter_dubbed(visible, language=dub_lang)
    elif any(entry["id"] == catalog_id for entry in preview_user.get("custom_catalogs") or []):
        visible = await apply_catalog_dub_filter(visible, preview_user, catalog_id)
    visible = await apply_content_filters(visible, preview_user, catalog_id, context="catalog")

    posters = []
    candidates = (
        await _mdblist_preview_posters(visible, user.get("hide_nsfw", True))
        if kind == "mdblist" and any(not meta.get("poster") for meta in visible[:PREVIEW_POSTER_LIMIT])
        else (meta.get("poster") for meta in visible)
    )
    for p in candidates:
        if isinstance(p, str) and p.startswith("https://") and p not in posters:
            posters.append(p)
        if len(posters) >= PREVIEW_POSTER_LIMIT:
            break

    if kind == "mdblist":
        if total > mdblist_api.MAX_ITEMS:
            base_message = f"Found {len(visible)} anime in the first {mdblist_api.MAX_ITEMS} of {total} titles."
        else:
            base_message = f"{len(visible)} of {total} titles are anime and were added"
    elif len(visible) == 0:
        base_message = "No matching anime titles found."
    else:
        base_message = f"Found {len(visible)} anime titles."
    message = base_message
    if posters and len(posters) < len(visible):
        # The strip is only a sample; say so, or "100 titles" next to a sample strip reads like a bug.
        message = f"{base_message.rstrip('.')}. Here are the first {len(posters)}."

    response_body = {
        "ok": True,
        "posters": posters,
        "count": len(visible),
        "matched": matched,
        "total": total,
        "base_message": base_message,
        "message": message,
        "params": canonical,
    }
    if include_metas:
        localized = _localize_meta_titles(visible[:50], resolve_title_lang(preview_user))
        response_body["metas"] = await format_catalog_metas_async(
            localized, preview_user, "anime", str(catalog_id or "pending_preview")
        )
    return response_body, 200

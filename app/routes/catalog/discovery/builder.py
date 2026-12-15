import asyncio
import datetime
import re

from app.lib.anilist_covers import best_cover, is_expiring_url, stable_image
from app.lib.anilist_vocab import ANILIST_GENRE_SET
from app.api import anilist as anilist_api
from app.lib.id_resolver import bulk_resolve_to_kitsu, kitsu_id_from_kitsu_mappings
from app.lib.id_resolver.resolvers import gather_within
from app.lib.log import get_logger
from app.routes.catalog.sorting.content_filters import anilist_start_date, anilist_tags
from app.services.db import db

from .constants import STALE_SUBGENRE_AFTER, build_anilist_discovery_queries
from .fetchers import fetch_supplemental_discovery_data

logger = get_logger("catalog")

DISCOVER_SOURCES = ("blend", "anilist", "mal")
SOURCE_SWITCHABLE_DISCOVERY_IDS = (
    "anisync_trending",
    "anisync_top_airing",
    "anisync_highest_rated",
    "anisync_most_popular",
    "anisync_seasonal",
)


_KITSU_GENRE_ALIASES = {"Science Fiction": "Sci-Fi", "Magical Girl": "Mahou Shoujo"}


def split_kitsu_categories(categories: list[str] | None) -> tuple[list[str], list[str]]:
    """Split Kitsu category titles into AniList-compatible genres and non-genre tags."""
    genres: list[str] = []
    tags: list[str] = []
    seen_genres: set[str] = set()
    seen_tags: set[str] = set()
    for raw in categories or ():
        if not isinstance(raw, str) or not raw:
            continue
        mapped = _KITSU_GENRE_ALIASES.get(raw, raw)
        if mapped in ANILIST_GENRE_SET:
            if mapped not in seen_genres:
                seen_genres.add(mapped)
                genres.append(mapped)
        elif raw not in seen_tags:
            seen_tags.add(raw)
            tags.append(raw)
    return genres, tags


def _prev_season_pair(year: int, cur_season: str) -> tuple[int, str]:
    order = ("WINTER", "SPRING", "SUMMER", "FALL")
    idx = order.index(cur_season)
    if idx == 0:
        return year - 1, "FALL"
    return year, order[idx - 1]


def _jikan_start_season(item: dict) -> tuple[int | None, str]:
    start = ((item.get("aired") or {}).get("prop") or {}).get("from") or {}
    month = start.get("month")
    season = str(item.get("season") or "").lower()
    if not season and isinstance(month, int) and 1 <= month <= 12:
        season = ("winter", "spring", "summer", "fall")[(month - 1) // 3]
    return start.get("year") or item.get("year"), season


def map_mal_ranking_to_metas(
    items: list[dict],
    kitsu_mappings: dict[str, str],
    *,
    allowed_seasons: set[tuple[int, str]] | None = None,
    season_str: str | None = None,
    keep_unmapped: bool = False,
) -> list[dict]:
    """Map MAL API v2 ranking/season items (each `{node: {...}}`) into discovery metas."""
    metas = []
    seen = set()
    for row in items or []:
        node = row.get("node") if isinstance(row, dict) and isinstance(row.get("node"), dict) else row
        if not isinstance(node, dict):
            continue
        mal_id = str(node.get("id") or "")
        if not mal_id:
            continue
        if allowed_seasons is not None:
            st = node.get("start_season") or {}
            st_year = st.get("year")
            st_season = str(st.get("season") or "").lower()
            if not st_year or (int(st_year), st_season) not in allowed_seasons:
                continue
        kitsu_id = kitsu_mappings.get(f"mal:{mal_id}")
        if not kitsu_id and not keep_unmapped:
            continue
        stremio_id = f"kitsu:{kitsu_id}" if kitsu_id else f"mal:{mal_id}"
        if stremio_id in seen:
            continue
        seen.add(stremio_id)

        alt = node.get("alternative_titles") or {}
        title_dict = {
            "english": alt.get("en") or None,
            "romaji": node.get("title") or None,
            "userPreferred": node.get("title") or None,
            "native": alt.get("ja") or None,
        }
        canonical = title_dict["english"] or title_dict["userPreferred"] or "Unknown"
        pic = node.get("main_picture") or {}
        poster = pic.get("large") or pic.get("medium") or ""
        media_type = (node.get("media_type") or "tv").lower()
        stremio_type = "movie" if media_type == "movie" else "series"
        raw_desc = node.get("synopsis") or ""
        clean_desc = re.sub(r"<[^>]+>", "", raw_desc)
        clean_desc = clean_desc[:200] + "..." if len(clean_desc) > 200 else clean_desc
        start_date = str(node.get("start_date") or "")
        year = 0
        if len(start_date) >= 4 and start_date[:4].isdigit():
            year = int(start_date[:4])
        elif isinstance(node.get("start_season"), dict) and node["start_season"].get("year"):
            year = int(node["start_season"]["year"])

        metas.append(
            {
                "id": stremio_id,
                "type": stremio_type,
                "name": canonical,
                "title_obj": title_dict,
                "poster": poster,
                "background": None,
                "kitsu_id": kitsu_id,
                "mal_id": mal_id,
                "anilist_id": None,
                "description": clean_desc,
                "genres": [g.get("name") for g in (node.get("genres") or []) if isinstance(g, dict) and g.get("name")],
                "score": round(float(node.get("mean") or 0), 1),
                "episodes": int(node.get("num_episodes") or 0),
                "year": year,
                "status": node.get("status"),
                "start_date": start_date,
                "airing_at": None,
                "airing_day": None,
                "is_today": False,
                "season": season_str,
                "nsfw": node.get("nsfw") == "black",
            }
        )
    return metas


async def update_discovery_catalogs_cache() -> dict:
    now = datetime.datetime.now(datetime.UTC).replace(tzinfo=None)
    month = now.month
    year = now.year
    if month in [1, 2, 3]:
        cur_season = "WINTER"
        next_season = "SPRING"
        next_year = year
    elif month in [4, 5, 6]:
        cur_season = "SPRING"
        next_season = "SUMMER"
        next_year = year
    elif month in [7, 8, 9]:
        cur_season = "SUMMER"
        next_season = "FALL"
        next_year = year
    else:
        cur_season = "FALL"
        next_season = "WINTER"
        next_year = year + 1

    queries = build_anilist_discovery_queries(cur_season, next_season, year, next_year)

    data = {}
    for query in queries:
        try:
            res = await anilist_api._gql(None, query)
            data.update(res.get("data") or {})
        except Exception as e:
            logger.warning("AniList GraphQL discovery fetch failed (%s), relying on supplemental data...", type(e).__name__)

    # Fetch Jikan and Kitsu discovery lists in parallel
    supp = await fetch_supplemental_discovery_data()
    jikan_pop = supp["jikan_pop"]
    jikan_airing = supp["jikan_airing"]
    jikan_top = supp["jikan_top"]
    jikan_movies = supp["jikan_movies"]
    jikan_season_now = supp["jikan_season_now"]
    jikan_schedule = supp["jikan_schedule"]
    jikan_fav = supp["jikan_fav"]
    kitsu_pop = supp["kitsu_pop"]
    kitsu_rating = supp["kitsu_rating"]
    kitsu_airing = supp["kitsu_airing"]
    kitsu_season = supp["kitsu_season"]
    kitsu_movie = supp["kitsu_movie"]

    discovery_col = db.get_collection("discovery_catalogs_cache")
    expires_at = now + datetime.timedelta(hours=12)

    cat_map = {
        "anisync_trending": ("trending", jikan_airing, kitsu_airing),
        "anisync_highest_rated": ("highestRated", jikan_top, kitsu_rating),
        "anisync_most_popular": ("mostPopular", jikan_pop, kitsu_pop),
        "anisync_top_airing": ("topAiring", jikan_airing, kitsu_airing),
        "anisync_seasonal": ("seasonal", jikan_season_now, kitsu_season),
        "anisync_schedule": ("schedule", jikan_schedule, []),
        "anisync_spotlight": ("spotlightMovies", jikan_movies, kitsu_movie),
        "anisync_seasonal:Next Season": ("seasonalNext", [], []),
        "anisync_seasonal:Upcoming": ("seasonalUpcoming", [], []),
        "anisync_seasonal:Winter": ("seasonalWinter", [], []),
        "anisync_seasonal:Spring": ("seasonalSpring", [], []),
        "anisync_seasonal:Summer": ("seasonalSummer", [], []),
        "anisync_seasonal:Fall": ("seasonalFall", [], []),
        "anisync_spotlight:New Movies": ("spotlightNewMovies", [], []),
        "anisync_spotlight:Classic Masterpieces": ("spotlightClassics", jikan_fav, []),
        "anisync_spotlight:OVAs & Specials": ("spotlightOva", [], []),
    }

    # Collect all unique MAL and AniList IDs across all fetched discovery lists to resolve to Kitsu IDs
    all_mal_ids = set()
    all_al_ids = set()
    for page_name, jikan_list, _ in cat_map.values():
        media_list = (data.get(page_name) or {}).get("media") or []
        for m in media_list:
            if m.get("id"):
                all_al_ids.add(str(m["id"]))
            if m.get("idMal"):
                all_mal_ids.add(str(m["idMal"]))
        for j_item in jikan_list:
            j_id = j_item.get("mal_id")
            if j_id:
                all_mal_ids.add(str(j_id))

    kitsu_mappings = await bulk_resolve_to_kitsu(mal_ids=list(all_mal_ids), anilist_ids=list(all_al_ids), skip_external=True)

    # Collect items that still have no Kitsu ID and attempt direct Kitsu mappings lookup (max 60 items, 25s budget)
    unresolved_items: list[tuple[str, str, str | None]] = []
    seen_unresolved = set()

    for page_name, jikan_list, _ in cat_map.values():
        media_list = (data.get(page_name) or {}).get("media") or []
        for m in media_list:
            al_id = str(m.get("id") or "")
            mal_id = str(m.get("idMal") or "") if m.get("idMal") else None
            has_kitsu = (mal_id and kitsu_mappings.get(f"mal:{mal_id}")) or (al_id and kitsu_mappings.get(f"anilist:{al_id}"))
            if not has_kitsu and al_id and al_id not in seen_unresolved:
                seen_unresolved.add(al_id)
                unresolved_items.append(("anilist", al_id, mal_id))

        for j_item in jikan_list:
            j_id = str(j_item.get("mal_id") or "")
            if j_id and not kitsu_mappings.get(f"mal:{j_id}") and j_id not in seen_unresolved:
                seen_unresolved.add(j_id)
                unresolved_items.append(("mal", j_id, None))

    unresolved_items = unresolved_items[:60]
    if unresolved_items:
        async def _resolve_unmapped(site: str, ext_id: str, fallback_ext_id: str | None) -> tuple[str, str, str | None, str | None]:
            k_id = await kitsu_id_from_kitsu_mappings(site, ext_id, mal_id=fallback_ext_id if site == "anilist" else None)
            if not k_id and fallback_ext_id:
                fallback_site = "mal" if site == "anilist" else "anilist"
                k_id = await kitsu_id_from_kitsu_mappings(fallback_site, fallback_ext_id, anilist_id=ext_id if site == "anilist" else None)
            return site, ext_id, fallback_ext_id, k_id

        try:
            tasks = [_resolve_unmapped(s, eid, f_eid) for s, eid, f_eid in unresolved_items]
            results = await gather_within(tasks, timeout=25.0)
            for res in results:
                if isinstance(res, tuple):
                    s, eid, f_eid, k_id = res
                    if k_id:
                        kitsu_mappings[f"{s}:{eid}"] = k_id
                        if f_eid:
                            f_site = "mal" if s == "anilist" else "anilist"
                            kitsu_mappings[f"{f_site}:{f_eid}"] = k_id
        except Exception as e:
            logger.warning("Discovery Kitsu mappings batch resolution timed out or failed: %s", type(e).__name__)

    result_metas = {}
    anilist_only_metas = {}

    for cat_key, (page_name, jikan_list, kitsu_list) in cat_map.items():
        media_list = (data.get(page_name) or {}).get("media") or []
        cat_metas = []
        seen_stremio_ids = set()

        for m in media_list:
            al_id = str(m["id"])
            mal_id = str(m.get("idMal") or "")
            kitsu_id = kitsu_mappings.get(f"mal:{mal_id}") or kitsu_mappings.get(f"anilist:{al_id}")
            if not kitsu_id:
                continue
            stremio_id = f"kitsu:{kitsu_id}"

            if stremio_id in seen_stremio_ids:
                continue
            seen_stremio_ids.add(stremio_id)

            t_obj = m.get("title") or {}
            canonical = t_obj.get("userPreferred") or t_obj.get("english") or t_obj.get("romaji") or "Unknown"

            # Parse next airing details
            next_ep_data = m.get("nextAiringEpisode")
            airing_day = None
            is_today = False
            if next_ep_data and next_ep_data.get("airingAt"):
                airing_ts = next_ep_data["airingAt"]
                airing_dt = datetime.datetime.fromtimestamp(airing_ts, datetime.UTC)
                airing_day = airing_dt.strftime("%A")
                now_utc = datetime.datetime.now(datetime.UTC)
                is_today = (airing_dt.date() == now_utc.date())

            raw_desc = m.get("description") or ""
            clean_desc = re.sub(r"<[^>]+>", "", raw_desc)
            clean_desc = clean_desc[:200] + "..." if len(clean_desc) > 200 else clean_desc

            m_format = (m.get("format") or "tv").lower()
            stremio_type = "movie" if m_format == "movie" else "series"

            # Detect season string for seasonal catalog
            season_str = None
            if "season" in cat_key.lower() or "seasonal" in cat_key.lower():
                if "winter" in cat_key.lower():
                    season_str = "WINTER"
                elif "spring" in cat_key.lower():
                    season_str = "SPRING"
                elif "summer" in cat_key.lower():
                    season_str = "SUMMER"
                elif "fall" in cat_key.lower():
                    season_str = "FALL"
                else:
                    season_str = cur_season

            cat_metas.append(
                {
                    "id": stremio_id,
                    "type": stremio_type,
                    "name": canonical,
                    "title_obj": t_obj,
                    "poster": best_cover(m.get("coverImage")),
                    "background": m.get("bannerImage"),
                    "kitsu_id": kitsu_id,
                    "mal_id": mal_id,
                    "anilist_id": al_id,
                    "description": clean_desc,
                    "genres": m.get("genres") or [],
                    "status": m.get("status"),
                    "start_date": anilist_start_date(m.get("startDate")),
                    "tags": anilist_tags(m.get("tags")),
                    "score": round((m.get("averageScore") or 0) / 10, 1),
                    "episodes": m.get("episodes") or 0,
                    "year": (m.get("startDate") or {}).get("year") or m.get("seasonYear") or 0,
                    "airing_at": next_ep_data.get("airingAt") if next_ep_data else None,
                    "airing_day": airing_day,
                    "is_today": is_today,
                    "season": season_str,
                }
            )

        if cat_key in SOURCE_SWITCHABLE_DISCOVERY_IDS or cat_key.startswith("anisync_seasonal:"):
            anilist_only_metas[cat_key] = list(cat_metas)

        # Merge Jikan entries
        for j_item in jikan_list:
            mal_id = str(j_item.get("mal_id") or "")
            if not mal_id:
                continue
            kitsu_id = kitsu_mappings.get(f"mal:{mal_id}")
            if not kitsu_id:
                continue
            stremio_id = f"kitsu:{kitsu_id}"

            if stremio_id in seen_stremio_ids:
                continue
            seen_stremio_ids.add(stremio_id)

            titles = j_item.get("titles") or []
            title_dict = {}
            for t in titles:
                t_type = t.get("type", "").lower()
                if t_type == "english":
                    title_dict["english"] = t.get("title")
                elif t_type == "default":
                    title_dict["userPreferred"] = t.get("title")
                elif t_type == "japanese":
                    title_dict["native"] = t.get("title")
            canonical = title_dict.get("english") or title_dict.get("userPreferred") or j_item.get("title") or "Unknown"

            images = j_item.get("images") or {}
            jpg_imgs = images.get("jpg") or images.get("webp") or {}
            poster = jpg_imgs.get("large_image_url") or jpg_imgs.get("image_url") or ""

            j_type = (j_item.get("type") or "tv").lower()
            stremio_type = "movie" if j_type == "movie" else "series"

            raw_desc = j_item.get("synopsis") or ""
            clean_desc = re.sub(r"<[^>]+>", "", raw_desc)
            clean_desc = clean_desc[:200] + "..." if len(clean_desc) > 200 else clean_desc

            cat_metas.append(
                {
                    "id": stremio_id,
                    "type": stremio_type,
                    "name": canonical,
                    "title_obj": title_dict,
                    "poster": poster,
                    "background": None,
                    "kitsu_id": kitsu_id,
                    "mal_id": mal_id,
                    "anilist_id": None,
                    "description": clean_desc,
                    "genres": [g.get("name") for g in (j_item.get("genres") or []) if g.get("name")],
                    "status": j_item.get("status"),
                    "start_date": str((j_item.get("aired") or {}).get("from") or "").split("T", 1)[0],
                    "score": round(float(j_item.get("score") or 0), 1),
                    "episodes": j_item.get("episodes") or 0,
                    "year": int(j_item.get("year") or 0),
                    "airing_at": None,
                    "airing_day": None,
                    "is_today": False,
                    "season": cur_season if "seasonal" in cat_key.lower() else None,
                }
            )

        # Merge Kitsu entries
        for k_item in kitsu_list:
            k_id = str(k_item.get("id") or "")
            if not k_id:
                continue
            stremio_id = f"kitsu:{k_id}"
            if stremio_id in seen_stremio_ids:
                continue
            seen_stremio_ids.add(stremio_id)

            attrs = k_item.get("attributes") or {}
            titles = attrs.get("titles") or {}
            canonical = titles.get("en") or titles.get("en_jp") or attrs.get("canonicalTitle") or "Unknown"

            poster_obj = attrs.get("posterImage") or {}
            poster = stable_image(poster_obj, "large", "medium", "original")

            cover_obj = attrs.get("coverImage") or {}
            cover = stable_image(cover_obj, "large", "original", "small") or None

            subtype = (attrs.get("subtype") or "tv").lower()
            stremio_type = "movie" if subtype == "movie" else "series"

            raw_desc = attrs.get("synopsis") or ""
            clean_desc = raw_desc[:200] + "..." if len(raw_desc) > 200 else raw_desc
            k_genres, k_tags = split_kitsu_categories(k_item.get("_categories"))

            cat_metas.append(
                {
                    "id": stremio_id,
                    "type": stremio_type,
                    "name": canonical,
                    "title_obj": {"canonicalTitle": canonical, "titles": titles},
                    "poster": poster,
                    "background": cover,
                    "_kitsu_banner": cover,
                    "_kitsu_art_expired": not poster and is_expiring_url(str(poster_obj.get("large") or poster_obj.get("original") or "")),
                    "kitsu_id": k_id,
                    "mal_id": None,
                    "anilist_id": None,
                    "description": clean_desc,
                    "genres": k_genres,
                    "tags": k_tags,
                    "status": attrs.get("status"),
                    "start_date": attrs.get("startDate"),
                    "score": round(float(attrs.get("averageRating") or 0) / 10, 1),
                    "episodes": attrs.get("episodeCount") or 0,
                    "year": int((attrs.get("startDate") or "0000")[:4]) if attrs.get("startDate") else 0,
                    "airing_at": None,
                    "airing_day": None,
                    "is_today": False,
                    "season": cur_season if "seasonal" in cat_key.lower() else None,
                }
            )

        result_metas[cat_key] = cat_metas

    # Fallback protection: If seasonal subgenres returned empty from AniList, reuse current season list
    base_seasonal = result_metas.get("anisync_seasonal", [])
    if not result_metas.get("anisync_seasonal:Next Season"):
        result_metas["anisync_seasonal:Next Season"] = list(base_seasonal)
    if not result_metas.get("anisync_seasonal:Upcoming"):
        result_metas["anisync_seasonal:Upcoming"] = list(base_seasonal)

    base_spotlight = result_metas.get("anisync_spotlight", [])
    for sp_key in [
        "anisync_spotlight:New Movies",
        "anisync_spotlight:Classic Masterpieces",
        "anisync_spotlight:OVAs & Specials",
    ]:
        if not result_metas.get(sp_key):
            result_metas[sp_key] = list(base_spotlight)

    # Build MAL-only discovery rows via MAL API v2 (Jikan fallback if MAL API fails)
    mal_only_metas: dict[str, list[dict]] = {}
    prev_year, prev_season = _prev_season_pair(year, cur_season)
    allowed_trending_seasons = {(year, cur_season.lower()), (prev_year, prev_season.lower())}
    try:
        from app.api import mal as mal_api

        mal_airing, mal_popular, mal_top, mal_seasonal = await asyncio.gather(
            mal_api.get_anime_ranking("airing", limit=60),
            mal_api.get_anime_ranking("bypopularity", limit=50),
            mal_api.get_anime_ranking("all", limit=50),
            mal_api.get_seasonal_anime(year, cur_season, limit=50),
            return_exceptions=True,
        )
        mal_raw_by_cat = {
            "anisync_top_airing": mal_airing if isinstance(mal_airing, list) else [],
            "anisync_most_popular": mal_popular if isinstance(mal_popular, list) else [],
            "anisync_highest_rated": mal_top if isinstance(mal_top, list) else [],
            "anisync_seasonal": mal_seasonal if isinstance(mal_seasonal, list) else [],
            "anisync_trending": mal_airing if isinstance(mal_airing, list) else [],
        }
        extra_mal_ids = {
            str((row.get("node") or row).get("id"))
            for rows in mal_raw_by_cat.values()
            for row in rows
            if isinstance(row, dict) and (row.get("node") or row).get("id")
        }
        missing_mal_ids = [mid for mid in extra_mal_ids if f"mal:{mid}" not in kitsu_mappings]
        if missing_mal_ids:
            extra_map = await bulk_resolve_to_kitsu(mal_ids=missing_mal_ids, skip_external=True)
            kitsu_mappings.update(extra_map)

        for cat_key in SOURCE_SWITCHABLE_DISCOVERY_IDS:
            rows = mal_raw_by_cat.get(cat_key) or []
            if rows:
                mapped = map_mal_ranking_to_metas(
                    rows,
                    kitsu_mappings,
                    # MAL's season list also carries long-running shows (One Piece); keep this season's starts.
                    allowed_seasons=allowed_trending_seasons if cat_key == "anisync_trending"
                    else {(year, cur_season.lower())} if cat_key == "anisync_seasonal" else None,
                    season_str=cur_season if cat_key == "anisync_seasonal" else None,
                )
                if mapped:
                    mal_only_metas[cat_key] = mapped
    except Exception as e:
        logger.warning("MAL-only discovery fetch failed (%s), falling back to Jikan supplemental lists", type(e).__name__)

    # Jikan fallback for any switchable MAL-only row not populated by MAL API v2
    jikan_fallback_map = {
        "anisync_trending": jikan_airing,
        "anisync_top_airing": jikan_airing,
        "anisync_highest_rated": jikan_top,
        "anisync_most_popular": jikan_pop,
        "anisync_seasonal": jikan_season_now,
    }
    for cat_key in SOURCE_SWITCHABLE_DISCOVERY_IDS:
        if mal_only_metas.get(cat_key):
            continue
        fallback_items = jikan_fallback_map.get(cat_key) or []
        fallback_metas = []
        seen_fb = set()
        for j_item in fallback_items:
            if cat_key == "anisync_trending" and _jikan_start_season(j_item) not in allowed_trending_seasons:
                continue
            if cat_key == "anisync_seasonal" and _jikan_start_season(j_item) != (year, cur_season.lower()):
                continue
            mal_id = str(j_item.get("mal_id") or "")
            kitsu_id = kitsu_mappings.get(f"mal:{mal_id}") if mal_id else None
            if not kitsu_id:
                continue
            sid = f"kitsu:{kitsu_id}"
            if sid in seen_fb:
                continue
            seen_fb.add(sid)
            images = (j_item.get("images") or {}).get("jpg") or (j_item.get("images") or {}).get("webp") or {}
            fallback_metas.append(
                {
                    "id": sid,
                    "type": "movie" if (j_item.get("type") or "tv").lower() == "movie" else "series",
                    "name": j_item.get("title_english") or j_item.get("title") or "Unknown",
                    "title_obj": {"english": j_item.get("title_english"), "userPreferred": j_item.get("title")},
                    "poster": images.get("large_image_url") or images.get("image_url") or "",
                    "background": None,
                    "kitsu_id": kitsu_id,
                    "mal_id": mal_id,
                    "anilist_id": None,
                    "description": (j_item.get("synopsis") or "")[:200],
                    "genres": [g.get("name") for g in (j_item.get("genres") or []) if g.get("name")],
                    "status": j_item.get("status"),
                    "start_date": str((j_item.get("aired") or {}).get("from") or "").split("T", 1)[0],
                    "score": round(float(j_item.get("score") or 0), 1),
                    "episodes": j_item.get("episodes") or 0,
                    "year": int(j_item.get("year") or 0),
                    "airing_at": None,
                    "airing_day": None,
                    "is_today": False,
                    "season": cur_season if cat_key == "anisync_seasonal" else None,
                }
            )
        if fallback_metas:
            mal_only_metas[cat_key] = fallback_metas

    def _write_discovery_doc(cat_key: str, cat_metas: list[dict], source: str | None = None):
        query_filter = {"catalog_id": cat_key, "source": source} if source else {"catalog_id": cat_key, "source": {"$exists": False}}
        if not cat_metas:
            res = discovery_col.update_one(
                {**query_filter, "metas.0": {"$exists": True}},
                {"$set": {"expires_at": expires_at}},
            )
            if res.matched_count > 0:
                logger.info("Preserved existing healthy discovery cache for %s (%s) while extending expiry", cat_key, source or "blend")
                return
        doc_payload = {
            "catalog_id": cat_key,
            "metas": cat_metas,
            "expires_at": expires_at,
        }
        if source:
            doc_payload["source"] = source
        discovery_col.update_one(query_filter, {"$set": doc_payload}, upsert=True)

    from app.services.kitsu_art import fill_missing_posters

    for cat_metas in result_metas.values():
        await fill_missing_posters(cat_metas)

    # Save all discovery catalogs and sub-genre lists to database cache
    all_blend_writes_ok = True
    for cat_key, cat_metas in result_metas.items():
        try:
            _write_discovery_doc(cat_key, cat_metas, source=None)
        except Exception as ex:
            all_blend_writes_ok = False
            logger.error("Failed to write to discovery_catalogs_cache for %s: %s", cat_key, type(ex).__name__)

    if all_blend_writes_ok and result_metas:
        try:
            cleanup_res = discovery_col.delete_many(
                {
                    "source": {"$exists": False},
                    "catalog_id": {"$nin": list(result_metas.keys())},
                    "expires_at": {"$lt": now - STALE_SUBGENRE_AFTER},
                }
            )
            deleted_count = getattr(cleanup_res, "deleted_count", 0) or 0
            if deleted_count:
                logger.info("Deleted %d leftover stale discovery cache doc(s)", deleted_count)
        except Exception as ex:
            logger.error("Failed to clean up leftover discovery_catalogs_cache docs: %s", type(ex).__name__)

    for source_name, source_map in (("anilist", anilist_only_metas), ("mal", mal_only_metas)):
        for cat_key, cat_metas in source_map.items():
            try:
                _write_discovery_doc(cat_key, cat_metas, source=source_name)
            except Exception as ex:
                logger.error("Failed to write %s discovery cache for %s: %s", source_name, cat_key, type(ex).__name__)

    # Pre-warm AniZip clearlogo and fanart cache for top discovery items
    try:
        from app.lib.meta_providers import bg_warm_anizip

        unique_discovery = {}
        for m in (
            result_metas.get("anisync_trending", [])
            + result_metas.get("anisync_top_airing", [])
            + result_metas.get("anisync_most_popular", [])
            + result_metas.get("anisync_spotlight", [])
        ):
            aid = m.get("anilist_id")
            mid = m.get("mal_id")
            if (aid or mid) and m.get("id") and m["id"] not in unique_discovery:
                unique_discovery[m["id"]] = {"anilist_id": aid, "mal_id": mid}
        if unique_discovery:
            asyncio.create_task(bg_warm_anizip(list(unique_discovery.values())[:60]))
    except Exception as e:
        logger.warning("Failed to dispatch AniZip prewarm for discovery catalogs: %s", type(e).__name__)

    return result_metas

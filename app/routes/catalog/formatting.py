import asyncio
import datetime
import html
import re
import urllib.parse

from app.lib.anilist_covers import is_expiring_url
from app.lib.log import get_logger

logger = get_logger("catalog")
POSTER_PATH_SEGMENT = "badge"



def _replace_expiring_poster(m_copy: dict, get_al_cover) -> None:
    """Swap an empty or 15-minute signed Kitsu poster (also inside a badge URL) for a lasting one."""
    poster = m_copy.get("poster") or ""
    inner = poster
    if "/poster/" in poster and "url=" in poster:
        inner = urllib.parse.parse_qs(urllib.parse.urlparse(poster).query).get("url", [""])[0]
    if inner and not is_expiring_url(inner):
        return
    fallback = next(
        (u for u in (m_copy.get("poster_al"), m_copy.get("poster_mal")) if u and not is_expiring_url(u)),
        "",
    ) or (get_al_cover(m_copy.get("anilist_id")) if m_copy.get("anilist_id") else "")
    if not fallback:
        if is_expiring_url(inner):
            m_copy["poster"] = ""
        return
    if inner is not poster:
        parsed = urllib.parse.urlparse(poster)
        params = {k: v[0] for k, v in urllib.parse.parse_qs(parsed.query).items()}
        params["url"] = fallback
        m_copy["poster"] = f"{parsed.scheme}://{parsed.netloc}{parsed.path}?{urllib.parse.urlencode(params)}"
    else:
        m_copy["poster"] = fallback

def _parse_stremio_filters(extras: str) -> dict:
    if not extras:
        return {}
    filters = {}
    normalized = extras.replace("/", "&")
    for part in normalized.split("&"):
        if "=" not in part:
            continue
        k, v = part.split("=", 1)
        filters[k] = urllib.parse.unquote(v)
    return filters


def parse_iso_timestamp(ts_str: str) -> int:
    if not ts_str:
        return 0
    try:
        s = ts_str.replace("Z", "+00:00")
        dt = datetime.datetime.fromisoformat(s)
        return int(dt.timestamp())
    except Exception:
        return 0


def _normalize_title_lang(title_lang: str | None) -> str:
    """Normalize a title_language setting, defaulting empty/None values to 'english'."""
    if isinstance(title_lang, str):
        norm = title_lang.strip().lower()
        return norm or "english"
    return "english"


def get_anilist_title(title_obj: dict, title_lang: str | None) -> str:
    if not title_obj:
        return "Unknown"
    title_lang = _normalize_title_lang(title_lang)
    if title_lang == "english":
        return title_obj.get("english") or title_obj.get("userPreferred") or title_obj.get("romaji") or "Unknown"
    elif title_lang == "romaji":
        return title_obj.get("romaji") or title_obj.get("userPreferred") or title_obj.get("english") or "Unknown"
    elif title_lang == "japanese":
        return title_obj.get("native") or title_obj.get("romaji") or title_obj.get("userPreferred") or "Unknown"
    else:  # default / canonical
        return title_obj.get("userPreferred") or title_obj.get("english") or title_obj.get("romaji") or "Unknown"


def get_kitsu_title(
    attrs: dict,
    title_lang: str | None,
    kitsu_id: str | int | None = None,
    english_titles: dict[str, str] | None = None,
) -> str:
    if not attrs:
        return "Unknown"
    title_lang = _normalize_title_lang(title_lang)
    titles = attrs.get("titles", {})
    if title_lang == "english":
        if english_titles and kitsu_id is not None and not isinstance(kitsu_id, bool):
            cached_en = english_titles.get(str(kitsu_id).removeprefix("kitsu:").strip())
            if isinstance(cached_en, str) and cached_en.strip():
                return cached_en.strip()
        return titles.get("en") or titles.get("en_us") or attrs.get("canonicalTitle") or titles.get("en_jp") or "Unknown"
    elif title_lang == "romaji":
        return titles.get("en_jp") or attrs.get("canonicalTitle") or titles.get("en") or "Unknown"
    elif title_lang == "japanese":
        return titles.get("ja_jp") or titles.get("en_jp") or attrs.get("canonicalTitle") or "Unknown"
    else:  # default / canonical
        return attrs.get("canonicalTitle") or titles.get("en") or titles.get("en_jp") or "Unknown"


def get_mal_title(node: dict, title_lang: str | None) -> str:
    if not node:
        return ""
    title_lang = _normalize_title_lang(title_lang)
    alt_titles = node.get("alternative_titles", {})
    if title_lang == "english":
        return alt_titles.get("en") or node.get("title") or ""
    elif title_lang == "japanese":
        return alt_titles.get("ja") or node.get("title") or ""
    else:  # romaji or default
        return node.get("title") or ""


def prefetch_simkl_cache_titles(shows: list[dict], title_lang: str | None) -> dict[str, str]:
    """
    Bulk prefetch cached titles for a list of Simkl items using single $in queries
    with strict field projections, replacing per-item N+1 queries.
    Returns a dict mapping item identity (e.g. "al_{id}", "mal_{id}", "kitsu_{id}") -> localized title.
    """
    if not shows:
        return {}
    title_lang = _normalize_title_lang(title_lang)
    if title_lang == "romaji":
        return {}

    try:
        from app.services.db import db

        mal_without_al = set()
        al_ids = set()
        kitsu_ids = set()

        for s in shows:
            if not isinstance(s, dict):
                continue
            ids = s.get("ids") or {}
            if not ids and ("show" in s or "anime" in s):
                inner = s.get("show") or s.get("anime") or {}
                ids = inner.get("ids") or {}
            aid = str(ids.get("anilist") or "").strip()
            mid = str(ids.get("mal") or "").strip()
            kid = str(ids.get("kitsu") or "").strip()

            if aid and aid.isdigit():
                al_ids.add(int(aid))
            elif mid and mid.isdigit():
                mal_without_al.add(str(mid))
            if kid:
                kitsu_ids.add(str(kid))

        resolved_mal_to_al = {}
        if mal_without_al:
            clean_mids = [m for m in mal_without_al if len(m) <= 12]
            q_vals = clean_mids + [int(m) for m in clean_mids]
            docs = list(
                db.get_collection("id_cache").find(
                    {"mal_id": {"$in": q_vals}},
                    {"mal_id": 1, "anilist_id": 1, "_id": 0},
                )
            )
            for d in docs:
                m = str(d.get("mal_id") or "")
                a = str(d.get("anilist_id") or "")
                if m and a and a.isdigit():
                    resolved_mal_to_al[m] = a
                    al_ids.add(int(a))

        al_airing_map = {}
        if al_ids:
            for d in db.get_collection("anilist_airing_cache").find(
                {"anilist_id": {"$in": list(al_ids)}},
                {"anilist_id": 1, "title": 1, "_id": 0},
            ):
                aid = d.get("anilist_id")
                if aid and d.get("title"):
                    t = get_anilist_title(d["title"], title_lang)
                    if t and t != "Unknown":
                        al_airing_map[str(aid)] = t

        al_meta_map = {}
        needed_al_meta = [a for a in al_ids if str(a) not in al_airing_map]
        if needed_al_meta:
            for d in db.get_collection("anilist_meta_cache").find(
                {"anilist_id": {"$in": needed_al_meta}},
                {"anilist_id": 1, "data.title": 1, "_id": 0},
            ):
                aid = d.get("anilist_id")
                if aid and d.get("data", {}).get("title"):
                    t = get_anilist_title(d["data"]["title"], title_lang)
                    if t and t != "Unknown":
                        al_meta_map[str(aid)] = t

        kitsu_map = {}
        if kitsu_ids:
            from app.services.english_titles import read_english_titles_cache

            clean_kids = [k for k in kitsu_ids if len(k) <= 12]
            eng_titles = (
                {k: v for k, v in read_english_titles_cache(clean_kids).items() if v}
                if title_lang == "english"
                else {}
            )
            k_q = clean_kids + [int(k) for k in clean_kids if k.isdigit()]
            for d in db.get_collection("kitsu_meta_cache").find(
                {"kitsu_id": {"$in": k_q}},
                {"kitsu_id": 1, "data.attributes": 1, "data.data.attributes": 1, "_id": 0},
            ):
                kid = str(d.get("kitsu_id") or "")
                data_obj = d.get("data") or {}
                attrs = data_obj.get("attributes") or (data_obj.get("data") or {}).get("attributes")
                if kid and attrs:
                    t = get_kitsu_title(attrs, title_lang, kitsu_id=kid, english_titles=eng_titles)
                    if t and t != "Unknown":
                        kitsu_map[kid] = t

        results = {}
        for s in shows:
            if not isinstance(s, dict):
                continue
            ids = s.get("ids") or {}
            if not ids and ("show" in s or "anime" in s):
                inner = s.get("show") or s.get("anime") or {}
                ids = inner.get("ids") or {}
            aid = str(ids.get("anilist") or "").strip()
            mid = str(ids.get("mal") or "").strip()
            kid = str(ids.get("kitsu") or "").strip()
            if not aid and mid in resolved_mal_to_al:
                aid = resolved_mal_to_al[mid]

            t = None
            if aid and aid in al_airing_map:
                t = al_airing_map[aid]
            elif aid and aid in al_meta_map:
                t = al_meta_map[aid]
            elif kid and kid in kitsu_map:
                t = kitsu_map[kid]

            if t:
                if aid:
                    results[f"al_{aid}"] = t
                if mid:
                    results[f"mal_{mid}"] = t
                if kid:
                    results[f"kitsu_{kid}"] = t
        return results
    except Exception as e:
        logger.error("Failed to bulk prefetch Simkl titles: %s", type(e).__name__)
        return {}


def get_simkl_display_title(
    show_obj: dict,
    title_lang: str | None,
    bulk_details: dict | None = None,
    prefetched_titles: dict | None = None,
) -> str:
    if not show_obj or not isinstance(show_obj, dict):
        return ""
    title_lang = _normalize_title_lang(title_lang)

    raw_title = show_obj.get("title") or (show_obj.get("show") or {}).get("title") or ""
    if title_lang == "romaji":
        return raw_title

    ids = show_obj.get("ids") or {}
    if not ids and ("show" in show_obj or "anime" in show_obj):
        inner = show_obj.get("show") or show_obj.get("anime") or {}
        ids = inner.get("ids") or {}

    al_id = str(ids.get("anilist") or "")
    mal_id = str(ids.get("mal") or "")
    kitsu_id = str(ids.get("kitsu") or "")

    # 1. Check in-memory bulk_details (AniList media objects)
    if bulk_details:
        al_media = None
        if al_id and al_id in bulk_details:
            al_media = bulk_details[al_id]
        elif mal_id and mal_id in bulk_details:
            al_media = bulk_details[mal_id]
        if al_media and al_media.get("title"):
            t = get_anilist_title(al_media["title"], title_lang)
            if t and t != "Unknown":
                return t

    # 2. Check explicit title in Simkl payload
    if title_lang == "english" and show_obj.get("en_title"):
        return show_obj["en_title"]

    # 3. Check prefetched bulk cache lookup
    if prefetched_titles:
        if al_id and f"al_{al_id}" in prefetched_titles:
            return prefetched_titles[f"al_{al_id}"]
        if mal_id and f"mal_{mal_id}" in prefetched_titles:
            return prefetched_titles[f"mal_{mal_id}"]
        if kitsu_id and f"kitsu_{kitsu_id}" in prefetched_titles:
            return prefetched_titles[f"kitsu_{kitsu_id}"]

    # 4. Fallback to individual local database caches (zero external network latency)
    try:
        from app.services.db import db

        if not al_id and mal_id:
            try:
                id_doc = db.get_collection("id_cache").find_one({"mal_id": str(mal_id)})
                if id_doc and id_doc.get("anilist_id"):
                    al_id = str(id_doc["anilist_id"])
            except Exception:
                pass

        if al_id and al_id.isdigit():
            # Check anilist_airing_cache
            airing_doc = db.get_collection("anilist_airing_cache").find_one({"anilist_id": int(al_id)})
            if airing_doc and airing_doc.get("title"):
                t = get_anilist_title(airing_doc["title"], title_lang)
                if t and t != "Unknown":
                    return t

            # Check anilist_meta_cache
            meta_doc = db.get_collection("anilist_meta_cache").find_one({"anilist_id": int(al_id)})
            if meta_doc and meta_doc.get("data", {}).get("title"):
                t = get_anilist_title(meta_doc["data"]["title"], title_lang)
                if t and t != "Unknown":
                    return t

        if kitsu_id:
            k_query = {"$or": [{"kitsu_id": str(kitsu_id)}, {"kitsu_id": int(kitsu_id)}]} if str(kitsu_id).isdigit() else {"kitsu_id": str(kitsu_id)}
            kdoc = db.get_collection("kitsu_meta_cache").find_one(k_query)
            if kdoc and kdoc.get("data", {}).get("attributes"):
                from app.services.english_titles import read_english_titles_cache

                eng_titles = (
                    {k: v for k, v in read_english_titles_cache([str(kitsu_id)]).items() if v}
                    if title_lang == "english"
                    else {}
                )
                t = get_kitsu_title(
                    kdoc["data"]["attributes"], title_lang, kitsu_id=kitsu_id, english_titles=eng_titles
                )
                if t and t != "Unknown":
                    return t
    except Exception as e:
        logger.error("Failed to query local cache for Simkl title: %s", type(e).__name__)

    return raw_title


currently_fetching_pairs = set()
currently_fetching_pages = set()
jikan_semaphore = None


def get_jikan_semaphore():
    global jikan_semaphore
    if jikan_semaphore is None:
        jikan_semaphore = asyncio.Semaphore(1)
    return jikan_semaphore


async def background_fetch_and_cache_filler(mal_id: str, episode: int):
    episode = int(episode)
    page = (episode - 1) // 100 + 1
    page_pair = (str(mal_id), page)

    if page_pair in currently_fetching_pages:
        currently_fetching_pairs.discard((str(mal_id), episode))
        return
    currently_fetching_pages.add(page_pair)

    try:
        async with get_jikan_semaphore():
            await asyncio.sleep(1.0)  # Rate limiting safety sleep

            # Check cache again inside the lock
            from app.services.db import get_jikan_episode_flags, set_jikan_episode_flags

            cached = get_jikan_episode_flags(mal_id, episode)
            if cached is not None and cached["recap"] is not None:
                return

            from app.api.jikan import get_anime_episodes

            success = False
            episodes_data = await get_anime_episodes(mal_id, page=page)
            if episodes_data is not None:
                for item in episodes_data:
                    ep_num = item.get("mal_id")
                    if ep_num:
                        filler = bool(item.get("filler", False))
                        set_jikan_episode_flags(mal_id, ep_num, filler, bool(item.get("recap")))
                logger.info(
                    "Cached Jikan filler page %s for mal_id=%s (found %s episodes)", page, mal_id, len(episodes_data)
                )
                success = True

            # Mark an omitted episode without replacing its existing filler flag.
            if success:
                cached = get_jikan_episode_flags(mal_id, episode)
                if cached is None or cached["recap"] is None:
                    set_jikan_episode_flags(mal_id, episode, None, False)
    except Exception as e:
        logger.warning("Background Jikan filler fetch encountered error for mal_id=%s ep=%s: %s", mal_id, episode, type(e).__name__)
    finally:
        currently_fetching_pages.discard(page_pair)
        currently_fetching_pairs.discard((str(mal_id), episode))


def is_nsfw_meta(m: dict) -> bool:
    if not isinstance(m, dict):
        return False
    if m.get("is_adult") is True or m.get("isAdult") is True or m.get("nsfw") in (True, "black"):
        return True
    rating = str(m.get("rating") or m.get("age_rating") or m.get("ageRating") or "").lower().strip()
    if rating in ["rx", "r18", "hentai"] or "hentai" in rating or rating.startswith("rx"):
        return True
    genres = m.get("genres") or []
    if isinstance(genres, list):
        if any(str(g).lower().strip() == "hentai" for g in genres):
            return True
    return False


def get_known_nsfw_kitsu_ids(metas_list: list) -> set[str]:
    """Finds all Kitsu IDs in the given items that are flagged NSFW in id_cache or kitsu_meta_cache."""
    kitsu_ids_int = []
    kitsu_ids_str = []
    for m in metas_list:
        if not isinstance(m, dict):
            continue
        kid = None
        if m.get("kitsu_id"):
            kid = str(m["kitsu_id"]).strip()
        else:
            raw_id = str(m.get("id") or "").strip()
            if raw_id.startswith("kitsu:"):
                parts = raw_id.split(":")
                kid = parts[1] if len(parts) > 1 else None
            elif raw_id.isdigit():
                kid = raw_id
        if kid and kid.isdigit():
            kitsu_ids_str.append(kid)
            kitsu_ids_int.append(int(kid))

    nsfw_set = set()
    if not kitsu_ids_str:
        return nsfw_set

    try:
        from app.services.db import db

        for doc in db.get_collection("id_cache").find(
            {"kitsu_id": {"$in": kitsu_ids_int}, "kitsu_nsfw": True},
            {"kitsu_id": 1},
        ):
            nsfw_set.add(str(doc["kitsu_id"]))
        for doc in db.get_collection("kitsu_meta_cache").find(
            {"kitsu_id": {"$in": kitsu_ids_str}, "nsfw": True},
            {"kitsu_id": 1},
        ):
            nsfw_set.add(str(doc["kitsu_id"]))
    except Exception as e:
        logger.warning("Failed to query known nsfw kitsu ids: %s", type(e).__name__)

    return nsfw_set


def filter_adult_catalog_metas(metas: list[dict]) -> list[dict]:
    known_adult = get_known_nsfw_kitsu_ids(metas)
    return [
        meta for meta in metas
        if not is_nsfw_meta(meta)
        and str(meta.get("kitsu_id") or str(meta.get("id") or "").removeprefix("kitsu:")) not in known_adult
    ]


def format_catalog_metas(metas_list: list, user: dict, catalog_type: str, catalog_id: str | None = None) -> list:
    custom_types_map = {
        "Watching": "anime",
        "Plan to Watch": "anime",
        "Completed": "anime",
        "On Hold": "anime",
        "Dropped": "anime",
        "Planning": "anime",
        "Paused": "anime",
        "Repeating": "anime",
    }

    import urllib.parse

    from app.routes.catalog.sorting.preferences import resolve_title_lang
    from app.services.poster import get_poster_url

    title_lang = _normalize_title_lang(resolve_title_lang(user))
    catalog_shapes = (user.get("catalog_shapes") or {}) if user else {}
    catalog_configs = (user.get("catalog_configs") or {}) if user else {}
    cat_cfg = catalog_configs.get(catalog_id, {}) if isinstance(catalog_configs, dict) else {}
    is_landscape = bool(catalog_id and (cat_cfg.get("shape") == "landscape" or catalog_shapes.get(catalog_id) == "landscape"))
    is_watchlist_catalog = bool(
        catalog_id
        and any(
            catalog_id.startswith(p)
            for p in ["mal_", "anilist_", "simkl_", "kitsu_", "comb_"]
        )
    )
    hide_nsfw = user.get("hide_nsfw", True) if user else True
    nsfw_kitsu_ids = (
        get_known_nsfw_kitsu_ids(metas_list)
        if (hide_nsfw and not is_watchlist_catalog)
        else set()
    )
    english_titles_map = {}
    if title_lang == "english":
        from app.lib.meta_providers import _schedule_bg
        from app.services.english_titles import bg_warm_english_titles, read_english_titles_cache

        kitsu_title_ids = []
        for m in metas_list:
            if not isinstance(m, dict):
                continue
            t_obj = m.get("title_obj")
            if isinstance(t_obj, dict) and ("canonicalTitle" in t_obj or "titles" in t_obj):
                kid = str(m.get("kitsu_id") or "").strip() or (
                    str(m.get("id") or "").split(":", 1)[1]
                    if str(m.get("id") or "").startswith("kitsu:")
                    else ""
                )
                if kid:
                    kitsu_title_ids.append(kid)
        if kitsu_title_ids:
            cached_english = read_english_titles_cache(kitsu_title_ids)
            english_titles_map = {k: v for k, v in cached_english.items() if v}
            missing_english = [kid for kid in dict.fromkeys(kitsu_title_ids) if kid not in cached_english]
            if missing_english:
                try:
                    warm_batch = missing_english[:50]
                    _schedule_bg(lambda: bg_warm_english_titles(warm_batch))
                except (RuntimeError, Exception):
                    pass

    formatted_metas = []
    for m in metas_list:
        if hide_nsfw and not is_watchlist_catalog:
            raw_id = str(m.get("id") or "")
            kid = str(m.get("kitsu_id") or "")
            if not kid:
                if raw_id.startswith("kitsu:"):
                    parts = raw_id.split(":")
                    kid = parts[1] if len(parts) > 1 else ""
                elif raw_id.isdigit():
                    kid = raw_id
            if is_nsfw_meta(m) or (kid and kid in nsfw_kitsu_ids):
                continue

        m_copy = m.copy()
        if "title_obj" in m_copy:
            t_obj = m_copy["title_obj"]
            if t_obj:
                if "canonicalTitle" in t_obj or "titles" in t_obj:
                    item_kid = str(m_copy.get("kitsu_id") or "").strip() or (
                        str(m_copy.get("id") or "").split(":", 1)[1]
                        if str(m_copy.get("id") or "").startswith("kitsu:")
                        else ""
                    )
                    m_copy["name"] = get_kitsu_title(
                        t_obj, title_lang, kitsu_id=item_kid or None, english_titles=english_titles_map
                    )
                else:
                    m_copy["name"] = get_anilist_title(t_obj, title_lang)

        item_type = m_copy.get("type")
        if item_type not in ["series", "movie"]:
            if item_type in custom_types_map:
                item_type = custom_types_map[item_type]
            elif catalog_type in custom_types_map:
                item_type = custom_types_map[catalog_type]
            else:
                item_type = "series"
        m_copy["type"] = item_type

        # Apply metadata provider poster preference (unless this is an individual tracker watchlist)
        from app.lib.meta_providers import get_al_cover, get_effective_meta_providers

        effective = get_effective_meta_providers(user)
        poster_pref = effective.get("poster", "kitsu")

        is_individual_tracker_catalog = bool(
            catalog_id and any(catalog_id.startswith(p) for p in ["mal_", "anilist_", "simkl_", "kitsu_"])
        )
        if not is_individual_tracker_catalog:
            new_poster = None
            if poster_pref == "anilist":
                al_poster = m_copy.get("poster_al")
                poster_val = m_copy.get("poster") or ""
                if not al_poster and (
                    poster_val.startswith("https://s4.anilist.co")
                    or "/anilist/" in poster_val
                ):
                    al_poster = poster_val
                if al_poster:
                    new_poster = al_poster
                elif m_copy.get("anilist_id"):
                    al_cov = get_al_cover(m_copy.get("anilist_id"))
                    if al_cov:
                        new_poster = al_cov
                        m_copy["poster_al"] = al_cov
            elif poster_pref == "mal":
                if m_copy.get("poster_mal"):
                    new_poster = m_copy["poster_mal"]
            elif poster_pref == "kitsu":
                if m_copy.get("poster_kitsu"):
                    new_poster = m_copy["poster_kitsu"]

            if new_poster:
                curr = m_copy.get("poster") or ""
                if "/poster/" in curr and "url=" in curr:
                    try:
                        parsed = urllib.parse.urlparse(curr)
                        q_params = {k: v[0] for k, v in urllib.parse.parse_qs(parsed.query).items()}
                        q_params["url"] = new_poster
                        base_u = f"{parsed.scheme}://{parsed.netloc}{parsed.path}"
                        m_copy["poster"] = f"{base_u}?{urllib.parse.urlencode(q_params)}"
                    except Exception:
                        m_copy["poster"] = new_poster
                else:
                    m_copy["poster"] = new_poster

        _replace_expiring_poster(m_copy, get_al_cover)

        current_poster = m_copy.get("poster") or ""
        clean_poster = current_poster
        is_badge = bool(m_copy.get("is_badge"))
        badge_query_params = dict(m_copy.get("badge_query_params") or {})
        badge_base_url = m_copy.get("badge_base_url") or ""

        # Check if this is a badge redirect poster URL (from serve_modified_poster)
        if "/poster/" in current_poster and "url=" in current_poster:
            is_badge = True
            try:
                parsed = urllib.parse.urlparse(current_poster)
                badge_base_url = f"{parsed.scheme}://{parsed.netloc}{parsed.path}"
                badge_query_params = {k: v[0] for k, v in urllib.parse.parse_qs(parsed.query).items()}
                clean_poster = badge_query_params.get("url", current_poster)
            except Exception:
                pass

        m_copy["clean_poster"] = clean_poster

        stremio_id = m_copy.get("id", "")
        kitsu_id = m_copy.get("kitsu_id")
        mal_id = m_copy.get("mal_id")
        anilist_id = m_copy.get("anilist_id")
        simkl_id = m_copy.get("simkl_id")
        imdb_id = m_copy.get("imdb_id")
        if not imdb_id and stremio_id.startswith("tt"):
            imdb_id = stremio_id

        if not kitsu_id and stremio_id.startswith("kitsu:"):
            kitsu_id = stremio_id.split(":")[1]
        elif not mal_id and stremio_id.startswith("mal:"):
            mal_id = stremio_id.split(":")[1]
        elif not anilist_id and stremio_id.startswith("anilist:"):
            anilist_id = stremio_id.split(":")[1]
        elif not simkl_id and stremio_id.startswith("simkl:"):
            simkl_id = stremio_id.split(":")[1]

        # Apply RPDB poster overlay if configured (supports per-catalog poster art on/off toggle)
        catalog_poster_arts = (user.get("catalog_poster_arts") or {}) if user else {}
        cat_art_override = catalog_poster_arts.get(catalog_id)
        if cat_art_override is None and user:
            cat_art_override = cat_cfg.get("poster_art")
        if cat_art_override is None and catalog_id == "anisync_search" and user:
            if not user.get("rpdb_in_search", True):
                cat_art_override = False

        is_art_disabled = (cat_art_override is False or cat_art_override in ("false", "off", "clean", "none"))

        ids_dict = {"imdb_id": imdb_id} if imdb_id else {}
        if is_landscape:
            resolved_landscape_art = get_poster_url(
                user=user,
                media_type=item_type,
                kitsu_id=kitsu_id,
                mal_id=mal_id,
                anilist_id=anilist_id,
                simkl_id=simkl_id,
                fallback_poster=clean_poster,
                provider_override=None,
                resolved_ids=ids_dict,
                shape="landscape",
                imdb_id=imdb_id,
            )
            provider = ((user.get("poster_provider") or "").lower() if user else "") or ("rpdb" if (user and user.get("rpdb_api_key")) else "none")
            custom_pat = (user.get("custom_poster_pattern") or "") if user else ""
            # RPDB serves backdrop-default only on tier 2+ keys (t0/t1 get 403), and TOP Posters only when the
            # user turned backgrounds on in their dashboard, which we can't see; those keep the banner.
            rpdb_tier = str((user or {}).get("rpdb_api_key") or "").split("-", 1)[0].lower()
            if provider == "custom":
                supports_landscape = "{shape}" in custom_pat or "{endpoint}" in custom_pat
            else:
                supports_landscape = provider == "rpdb" and rpdb_tier.startswith("t") and rpdb_tier not in ("t0", "t1")
            if not is_art_disabled and supports_landscape and resolved_landscape_art and resolved_landscape_art != clean_poster:
                m_copy["_provider_landscape_art"] = resolved_landscape_art
        resolved_art = get_poster_url(
            user=user,
            media_type=item_type,
            kitsu_id=kitsu_id,
            mal_id=mal_id,
            anilist_id=anilist_id,
            simkl_id=simkl_id,
            fallback_poster=clean_poster,
            provider_override=None,
            resolved_ids=ids_dict,
            shape="poster",
            imdb_id=imdb_id or ids_dict.get("imdb_id"),
        )

        if ids_dict.get("imdb_id"):
            m_copy["imdb_id"] = ids_dict["imdb_id"]

        if resolved_art and resolved_art != clean_poster:
            if is_badge:
                # Keep clean poster as the base for new episode badges to avoid overlapping badge clutter
                art_poster = current_poster
            else:
                art_poster = resolved_art
        else:
            art_poster = current_poster if is_badge else clean_poster

        m_copy["art_poster"] = art_poster
        m_copy["is_badge"] = is_badge
        m_copy["badge_base_url"] = badge_base_url
        m_copy["badge_query_params"] = badge_query_params

        # If poster art is not disabled and art_poster is available, use it; otherwise preserve badge or clean_poster
        if (not is_art_disabled) and art_poster:
            m_copy["poster"] = art_poster
        else:
            m_copy["poster"] = current_poster if is_badge else clean_poster

        # Standardize score and year for consistent display across Stremio and web previews
        s_val = m_copy.get("score") if m_copy.get("score") is not None else m_copy.get("average_score")
        if s_val is None:
            s_val = m_copy.get("imdbRating")
        if s_val is not None:
            try:
                num_s = float(s_val)
                if num_s > 10:
                    num_s = num_s / 10.0
                if num_s > 0:
                    score_rounded = round(num_s, 1)
                    m_copy["score"] = score_rounded
                    if not m_copy.get("imdbRating"):
                        m_copy["imdbRating"] = f"{score_rounded:.1f}"
            except Exception:
                pass

        y_val = m_copy.get("year") or m_copy.get("releaseInfo")
        if y_val:
            try:
                m_yr = re.search(r'\b(19\d\d|20\d\d)\b', str(y_val))
                if m_yr:
                    yr_num = int(m_yr.group(1))
                    m_copy["year"] = yr_num
                    if not m_copy.get("releaseInfo"):
                        m_copy["releaseInfo"] = str(yr_num)
            except Exception:
                pass

        formatted_metas.append(m_copy)

    from app.lib.meta_providers import enrich_catalog_metas_artwork

    pattern_urls = {}
    landscape_overrides = enrich_catalog_metas_artwork(
        formatted_metas, user, landscape=is_landscape, pattern_urls=pattern_urls,
    )

    for index, m in enumerate(formatted_metas):
        m.pop("_kitsu_banner", None)
        provider_landscape_art = m.pop("_provider_landscape_art", None)
        landscape_override = landscape_overrides.get(index)
        art = pattern_urls.get(index, {})
        custom_landscape = art.get("landscape")
        bg = m.get("background")
        current_poster = str(m.get("poster") or "")
        clean_poster = str(m.get("clean_poster") or "")
        has_badge = bool(m.get("is_badge") or ("/poster/" in current_poster and "badge=new" in current_poster))

        landscape_badge_url = None
        sequel_badge_url = None
        clean_bg = None
        if bg and isinstance(bg, str) and bg.strip():
            clean_bg = bg.strip()

        base_bg = clean_bg or clean_poster or (current_poster if not has_badge else None)
        if has_badge and not custom_landscape:
            try:
                base_u = m.get("badge_base_url")
                b_params = dict(m.get("badge_query_params") or {})
                if not base_u:
                    parsed = urllib.parse.urlparse(current_poster)
                    base_u = f"{parsed.scheme}://{parsed.netloc}{parsed.path}"
                    b_params = {k: v[0] for k, v in urllib.parse.parse_qs(parsed.query).items()}

                if base_bg:
                    b_params["url"] = base_bg
                b_params["shape"] = "landscape"
                b_params["v"] = "hd_land_v3"
                if "_land" not in base_u and base_u.endswith(".jpg"):
                    base_u = base_u[:-4] + "_land.jpg"
                landscape_badge_url = f"{base_u}?{urllib.parse.urlencode(b_params)}"
                if landscape_override:
                    b_params["url"] = landscape_override
                    sequel_badge_url = f"{base_u}?{urllib.parse.urlencode(b_params)}"
            except Exception as e:
                logger.warning("Failed to construct landscape badge URL: %s", type(e).__name__)

        # Explicitly retain both portrait and landscape versions so preview modals and clients can toggle cleanly
        portrait_poster = current_poster
        if custom_landscape:
            landscape_poster = custom_landscape
        elif has_badge:
            landscape_poster = sequel_badge_url or landscape_badge_url
        elif provider_landscape_art:
            landscape_poster = provider_landscape_art
        else:
            landscape_poster = landscape_override or clean_bg or clean_poster or current_poster

        m["portrait_poster"] = portrait_poster
        m["landscape_poster"] = landscape_poster

        if is_landscape:
            m["posterShape"] = "landscape"
            m["poster"] = landscape_poster
            # Update background with landscape badge so clients (such as Nuvio) that force
            # landscape row views will display the new episode badge on the 16:9 backdrop card
            if landscape_poster and (custom_landscape or user.get("custom_background_pattern")):
                m["background"] = landscape_poster
            elif landscape_badge_url:
                m["background"] = landscape_badge_url
        else:
            m["posterShape"] = "poster"
            m["poster"] = portrait_poster
            if art.get("background"):
                m["background"] = art["background"]
        if art.get("logo"):
            m["logo"] = art["logo"]

        # Unescape HTML entities in card text (e.g. &amp;, &#039;, &quot;)
        if isinstance(m.get("name"), str) and "&" in m["name"]:
            m["name"] = html.unescape(m["name"])
        if isinstance(m.get("description"), str) and "&" in m["description"]:
            m["description"] = html.unescape(m["description"])

    return formatted_metas


async def format_catalog_metas_async(metas_list: list, user: dict, catalog_type: str, catalog_id: str | None = None) -> list:
    """Runs format_catalog_metas in a worker thread (its Mongo reads are blocking) while letting it
    schedule background warm-ups back on this event loop."""
    from app.lib.meta_providers import BG_LOOP

    BG_LOOP.set(asyncio.get_running_loop())
    return await asyncio.to_thread(format_catalog_metas, metas_list, user, catalog_type, catalog_id)

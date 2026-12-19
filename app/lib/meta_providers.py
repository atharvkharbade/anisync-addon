import asyncio
import contextvars
from collections import defaultdict
from urllib.parse import urlsplit

from app.lib.anilist_covers import stable_image
from app.lib.art_patterns import entry_art_season, fill_art_pattern, tmdb_from_mapping
from app.lib.languages import normalize_metadata_language

# Event loop to schedule background warm-ups on when the enrichment runs in a worker thread (asyncio.to_thread).
from app.lib.log import get_logger
from config import Config

logger = get_logger("meta")


BG_LOOP: contextvars.ContextVar = contextvars.ContextVar("anisync_bg_loop", default=None)
_bg_tasks: set = set()


def _schedule_bg(make_coro) -> None:
    """Start make_coro() as a background task, from the event loop thread or from a worker thread."""
    def _start(loop):
        task = loop.create_task(make_coro())
        _bg_tasks.add(task)
        task.add_done_callback(_bg_tasks.discard)

    try:
        _start(asyncio.get_running_loop())
        return
    except RuntimeError:
        pass
    loop = BG_LOOP.get()
    if loop is not None and loop.is_running() and not loop.is_closed():
        loop.call_soon_threadsafe(_start, loop)


def normalize_backdrop_pref(val: str | None) -> str:
    """
    Normalizes backdrop preference strings.
    - 'anilist' -> 'tvdb' (legacy setting)
    - 'fanart' -> 'cinemeta' (legacy rename)
    - allows 'cinemeta', 'tvdb', 'kitsu', 'fanarttv'
    - any unknown / empty value falls back to 'cinemeta'
    """
    cleaned = (val or "").strip().lower()
    # Phase 2: remove after v1_6_legacy_settings has run on prod
    if cleaned == "anilist":
        return "tvdb"
    if cleaned == "fanart":
        return "cinemeta"
    if cleaned in ("cinemeta", "tvdb", "kitsu", "fanarttv"):
        return cleaned
    return "cinemeta"


def _normalize_provider_choice(val: str | None, allowed: tuple[str, ...], default: str) -> str:
    cleaned = (val or "").strip().lower()
    return cleaned if cleaned in allowed else default


def get_effective_metadata_language(user: dict | None) -> str:
    """Return the normalized metadata localization language for a user (defaults to 'eng')."""
    return normalize_metadata_language(user.get("metadata_language") if user else None)


_POSTER_SOURCES = ("anilist", "kitsu", "mal", "tvdb")


def _artwork_override(user: dict | None, key: str, pref: str) -> str | None:
    """An explicit Artwork sources pick, or None to follow the Metadata provider.

    Older saves (no ``artwork_sources_independent``) only meant anything on Custom, so on the
    presets they are treated as "follow" rather than suddenly switching people's artwork.
    """
    if not user:
        return None
    val = (user.get(key) or "").strip().lower()
    if not val or val == "auto":
        return None
    if pref != "custom" and not user.get("artwork_sources_independent"):
        return None
    if key == "meta_poster_provider":
        return val if val in _POSTER_SOURCES else None
    return normalize_backdrop_pref(val)


def get_effective_meta_providers(user: dict | None) -> dict:
    providers = _bundle_meta_providers(user)
    pref = (user.get("metadata_provider", "kitsu") or "kitsu").strip().lower() if user else "kitsu"
    if pref != "custom":
        poster = _artwork_override(user, "meta_poster_provider", pref)
        backdrop = _artwork_override(user, "meta_backdrop_provider", pref)
        if poster:
            providers["poster"] = poster
        if backdrop:
            providers["backdrop"] = backdrop
    return providers


def _bundle_meta_providers(user: dict | None) -> dict:
    pref = (user.get("metadata_provider", "kitsu") or "kitsu").strip().lower() if user else "kitsu"
    language = get_effective_metadata_language(user)
    if pref == "custom":
        backdrop_val = normalize_backdrop_pref(user.get("meta_backdrop_provider"))
        return {
            "synopsis": _normalize_provider_choice(
                user.get("meta_synopsis_provider"),
                ("kitsu", "mal", "anilist", "tvdb"),
                "kitsu",
            ),
            "episodes": _normalize_provider_choice(
                user.get("meta_episodes_provider"),
                ("anizp", "kitsu", "mal", "tvdb"),
                "anizp",
            ),
            "poster": _normalize_provider_choice(
                user.get("meta_poster_provider"),
                ("anilist", "kitsu", "mal", "tvdb"),
                "anilist",
            ),
            "backdrop": backdrop_val,
            "airing": _normalize_provider_choice(
                user.get("meta_airing_provider"),
                ("anilist", "mal", "kitsu"),
                "anilist",
            ),
            "language": language,
        }
    elif pref == "mal":
        return {
            "synopsis": "mal",
            "episodes": "anizp",
            "poster": "mal",
            "backdrop": "cinemeta",
            "airing": "mal",
            "language": language,
        }
    elif pref == "anilist":
        return {
            "synopsis": "anilist",
            "episodes": "anizp",
            "poster": "anilist",
            "backdrop": "cinemeta",
            "airing": "anilist",
            "language": language,
        }
    elif pref == "tvdb":
        return {
            "synopsis": "tvdb",
            "episodes": "tvdb",
            "poster": "tvdb",
            "backdrop": "tvdb",
            "airing": "anilist",
            "language": language,
        }
    else:  # kitsu
        return {
            "synopsis": "kitsu",
            "episodes": "anizp",
            "poster": "kitsu",
            "backdrop": "cinemeta",
            "airing": "anilist",
            "language": language,
        }


def get_al_cover(aid: str | int | None) -> str:
    """Convenience accessor to retrieve cached AniList cover image URL."""
    from app.services.db import get_al_cover as _get_al_cover

    return _get_al_cover(aid)


def clean_imdb_id(val) -> str | None:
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
    if val and not val.startswith("tt") and val.isdigit():
        val = f"tt{val}"
    return val if (val and val.startswith("tt")) else None


BACKDROP_ORDER = {
    "cinemeta": ("cinemeta", "tvdb", "kitsu"),
    "tvdb": ("tvdb", "cinemeta", "kitsu"),
    "kitsu": ("kitsu", "tvdb", "cinemeta"),
    "fanarttv": ("fanarttv", "cinemeta", "tvdb", "kitsu"),
}


def pick_backdrop(
    pref: str,
    sources: dict[str, str | None],
    extras: list[str | None] = (),
    disallow: str | None = None,
) -> str | None:
    """
    Deterministic backdrop selector shared between catalog enrichment and meta detail routes.
    Prioritizes according to user preference, cascading safely to alternative 16:9 artwork sources.
    """
    normalized_pref = normalize_backdrop_pref(pref)
    order = BACKDROP_ORDER.get(normalized_pref, BACKDROP_ORDER["cinemeta"])

    for name in order:
        url = sources.get(name)
        if url and isinstance(url, str) and url.strip():
            if not disallow or url.strip() != disallow.strip():
                return url.strip()

    for url in extras:
        if url and isinstance(url, str) and url.strip():
            if not disallow or url.strip() != disallow.strip():
                return url.strip()

    return None


_ENTRY_ID_FIELDS = ("kitsu_id", "mal_id", "anilist_id", "simkl_id")


def _match_fribb_seasons(items: list[dict], docs: list[dict], *, use_backdrops: bool = True) -> None:
    by_tracker_id = defaultdict(set)
    for doc in docs:
        ids = tuple(str(doc.get(field) or "") for field in _ENTRY_ID_FIELDS)
        tvdb_id = str(doc.get("tvdb_id") or "").strip()
        season = doc.get("tvdb_season")
        pair = (tvdb_id, season if type(season) is int else None)
        for field, value in zip(_ENTRY_ID_FIELDS, ids, strict=True):
            if value:
                by_tracker_id[field, value].add((ids, pair))

    for item in items:
        if (item["meta"].get("type") or "").lower() == "movie":
            continue
        ids = tuple(item[field] or "" for field in _ENTRY_ID_FIELDS)
        matches = set()
        for field, value in zip(_ENTRY_ID_FIELDS, ids, strict=True):
            if value:
                matches.update(by_tracker_id.get((field, value), ()))
        if not matches or any(
            any(given and mapped and given != mapped for given, mapped in zip(ids, mapped_ids, strict=True))
            for mapped_ids, _ in matches
        ):
            continue
        season_mappings = {(mapped_ids[0], pair) for mapped_ids, pair in matches}
        if len(season_mappings) == 1:
            kitsu_id, (tvdb_id, season) = season_mappings.pop()
            item["art_season"] = season
            if use_backdrops and tvdb_id and season is not None and season >= 2:
                item["fribb_season"] = (tvdb_id, season, kitsu_id)


def _is_kitsu_banner(url: str | None) -> bool:
    if not isinstance(url, str):
        return False
    try:
        parsed = urlsplit(url)
        return (
            parsed.scheme in ("http", "https")
            and parsed.hostname in ("media.kitsu.app", "media.kitsu.io")
            # Old: /anime/cover_images/<id>/..., new: /anime/<id>/cover_image/...
            and parsed.path.startswith("/anime/")
            and ("/cover_images/" in parsed.path or "/cover_image/" in parsed.path)
        )
    except ValueError:
        return False


def _cached_kitsu_cover(data: dict) -> str | None:
    payload = data.get("data")
    attributes = payload.get("attributes") if isinstance(payload, dict) else None
    cover = attributes.get("coverImage") if isinstance(attributes, dict) else None
    if isinstance(cover, dict):
        return stable_image(cover, "original", "large", "medium") or None
    return None


def _pick_sequel_backdrop(
    item: dict,
    fanart: dict[str, dict],
    kitsu: dict[str, dict],
    tvdb: dict[str, list[dict]],
    anizp_entries: tuple[dict | None, ...],
    backdrop_pref: str,
    disallow: tuple[str, ...],
    tmdb_images: dict[str, list[dict]] | None = None,
) -> str | None:
    from app.services.fanart import pick_fanart_seasonthumb, rank_fanart_series_backgrounds
    from app.services.tmdb_images import rank_tmdb_backdrops
    from app.services.tvdb import rank_tvdb_backgrounds

    tvdb_id, season, kitsu_id = item["fribb_season"]
    key = f"tv_{tvdb_id}"
    fanart_data = fanart.get(key)
    seasonthumb = pick_fanart_seasonthumb(fanart_data, season, disallow=disallow)
    if seasonthumb:
        return seasonthumb

    meta = item["meta"]
    original_background = meta.get("background")
    kitsu_banner = None
    for banner in (
        meta.get("_kitsu_banner"),
        meta.get("kitsu_cover"),
        original_background if _is_kitsu_banner(original_background) else None,
        _cached_kitsu_cover(kitsu.get(kitsu_id, {})),
    ):
        if isinstance(banner, str) and banner.strip() and banner.strip() not in disallow:
            kitsu_banner = banner.strip()
            break

    # Respect an explicit Kitsu backdrop preference; otherwise prefer native 16:9 sources first
    # because Kitsu cover banners are ultra-wide (~3:1) and crop heavily on landscape cards.
    if backdrop_pref == "kitsu" and kitsu_banner:
        return kitsu_banner

    if backdrop_pref == "fanarttv":
        ranked = rank_fanart_series_backgrounds(fanart_data)
    elif backdrop_pref == "tvdb":
        ranked = rank_tvdb_backgrounds(tvdb.get(key))
    else:
        ranked = []
    distinct = list(dict.fromkeys(url.strip() for url in ranked if isinstance(url, str) and url.strip()))
    if len(distinct) >= season and distinct[season - 1] not in disallow:
        return distinct[season - 1]

    tmdb_tv_id = item.get("tmdb_tv_id")
    if tmdb_tv_id and tmdb_images:
        ranked_tmdb = rank_tmdb_backdrops(tmdb_images.get(str(tmdb_tv_id)))
        unused = [url for url in ranked_tmdb if url not in disallow]
        if unused:
            return unused[(season - 1) % len(unused)]

    if kitsu_banner:
        return kitsu_banner

    for entry in anizp_entries:
        episodes = entry.get("episodes") if isinstance(entry, dict) else None
        episode_one = episodes.get("1") if isinstance(episodes, dict) else None
        image = episode_one.get("image") if isinstance(episode_one, dict) else None
        if isinstance(image, str) and image.strip() and image.strip() not in disallow:
            return image.strip()
    return None


def enrich_catalog_metas_artwork(
    metas: list[dict], user: dict | None = None, *, landscape: bool = False,
    pattern_urls: dict[int, dict[str, str]] | None = None,
) -> dict[int, str]:
    """Enriches catalog preview items with native 16:9 widescreen `background` and transparent `logo`
    for optimal rendering in modern clients like Nuvio (Hero catalog & Landscape poster mode).

    Uses zero-external-latency cached sources:
    - Background: AniList bannerImage, Kitsu coverImage, Simkl fanart, AniZip Fanart, Cinemeta background, Metahub background.
    - Logo: AniZip Clearlogo/Logo, Cinemeta logo, Metahub logo.

    Never falls back to stretching portrait posters (which causes pixelation/distortion).

    Returns landscape card overrides keyed by item index.
    """
    if not metas:
        return {}

    from app.services.db import db

    effective = get_effective_meta_providers(user)
    backdrop_pref = effective.get("backdrop", "cinemeta")
    landscape_overrides = {}
    prefs = user or {}
    patterns = {
        name: prefs[f"custom_{name}_pattern"]
        for name in ("background", "landscape", "logo")
        if pattern_urls is not None and prefs.get(f"custom_{name}_pattern") and (name != "background" or not landscape)
    }

    # 1. Gather all items and their known IDs
    extracted_items = []
    known_kitsu = set()
    known_mal = set()
    known_al = set()
    known_simkl = set()
    known_imdb = set()

    for m in metas:
        stremio_id = str(m.get("id") or "")
        kitsu_id = m.get("kitsu_id")
        mal_id = m.get("mal_id")
        anilist_id = m.get("anilist_id")
        simkl_id = m.get("simkl_id")
        imdb_id = clean_imdb_id(m.get("imdb_id"))

        if not kitsu_id and stremio_id.startswith("kitsu:"):
            kitsu_id = stremio_id.split(":")[1]
        elif not mal_id and stremio_id.startswith("mal:"):
            mal_id = stremio_id.split(":")[1]
        elif not anilist_id and stremio_id.startswith("anilist:"):
            anilist_id = stremio_id.split(":")[1]
        elif not simkl_id and stremio_id.startswith("simkl:"):
            simkl_id = stremio_id.split(":")[1]
        elif not imdb_id and stremio_id.startswith("tt"):
            imdb_id = clean_imdb_id(stremio_id)

        if kitsu_id:
            known_kitsu.add(str(kitsu_id))
        if mal_id:
            known_mal.add(str(mal_id))
        if anilist_id:
            known_al.add(str(anilist_id))
        if simkl_id:
            known_simkl.add(str(simkl_id))
        if imdb_id:
            known_imdb.add(imdb_id)

        extracted_items.append({
            "meta": m,
            "kitsu_id": str(kitsu_id) if kitsu_id else None,
            "mal_id": str(mal_id) if mal_id else None,
            "anilist_id": str(anilist_id) if anilist_id else None,
            "simkl_id": str(simkl_id) if simkl_id else None,
            "imdb_id": imdb_id,
            "tvdb_id": None,
        })

    # 2. Bulk resolve missing cross-tracker and IMDB IDs from local MongoDB (id_cache & fribb_mappings)
    id_map = {}

    or_clauses = []
    k_ints = [int(k) for k in known_kitsu if k.isdigit()]
    if k_ints:
        or_clauses.append({"kitsu_id": {"$in": k_ints}})
    m_strs = [m for m in known_mal if m]
    if m_strs:
        or_clauses.append({"mal_id": {"$in": m_strs}})
    al_strs = [a for a in known_al if a]
    if al_strs:
        or_clauses.append({"anilist_id": {"$in": al_strs}})
    s_strs = [s for s in known_simkl if s]
    s_ints = [int(s) for s in known_simkl if s.isdigit()]
    if s_strs:
        or_clauses.append({"simkl_id": {"$in": list(set(s_strs + s_ints))}})

    use_season_backdrops = landscape and backdrop_pref != "kitsu"
    if or_clauses:
        try:
            id_docs = list(db.id_cache.find({"$or": or_clauses}))
            fribb_docs = list(db.fribb_mappings.find({"$or": or_clauses}))
            if use_season_backdrops or patterns:
                _match_fribb_seasons(extracted_items, fribb_docs, use_backdrops=use_season_backdrops)

            for doc in fribb_docs + id_docs:
                k = str(doc["kitsu_id"]) if doc.get("kitsu_id") else None
                m_id = str(doc["mal_id"]) if doc.get("mal_id") else None
                a_id = str(doc["anilist_id"]) if doc.get("anilist_id") else None
                s_id = str(doc.get("simkl_id") or doc.get("simkl") or "") or None
                im_id = clean_imdb_id(doc.get("imdb_id"))

                tv_id = str(doc.get("tvdb_id") or doc.get("thetvdb_id") or "") or None

                keys_to_update = []
                for id_type, id_val in [("kitsu", k), ("mal", m_id), ("anilist", a_id), ("simkl", s_id)]:
                    if id_val:
                        keys_to_update.append((id_type, id_val))

                # Find any existing entry among these keys
                existing_entry = None
                for key_tuple in keys_to_update:
                    if key_tuple in id_map:
                        existing_entry = id_map[key_tuple]
                        break

                if not existing_entry:
                    existing_entry = {
                        "kitsu_id": k,
                        "mal_id": m_id,
                        "anilist_id": a_id,
                        "simkl_id": s_id,
                        "imdb_id": im_id,
                        "tvdb_id": tv_id,
                    }
                else:
                    if k and not existing_entry.get("kitsu_id"):
                        existing_entry["kitsu_id"] = k
                    if m_id and not existing_entry.get("mal_id"):
                        existing_entry["mal_id"] = m_id
                    if a_id and not existing_entry.get("anilist_id"):
                        existing_entry["anilist_id"] = a_id
                    if s_id and not existing_entry.get("simkl_id"):
                        existing_entry["simkl_id"] = s_id
                    if im_id and not existing_entry.get("imdb_id"):
                        existing_entry["imdb_id"] = im_id
                    if tv_id and not existing_entry.get("tvdb_id"):
                        existing_entry["tvdb_id"] = tv_id

                if patterns or use_season_backdrops:
                    for is_movie, field in ((True, "tmdb_movie_id"), (False, "tmdb_tv_id")):
                        tmdb_id = tmdb_from_mapping(doc, is_movie=is_movie)
                        if tmdb_id:
                            existing_entry.setdefault(field, tmdb_id)

                for key_tuple in keys_to_update:
                    id_map[key_tuple] = existing_entry
        except Exception as e:
            logger.error("enrich_catalog_metas_artwork: ID lookup failed: %s", type(e).__name__)

    # Propagate resolved IDs
    for item_info in extracted_items:
        resolved = None
        if item_info["kitsu_id"] and ("kitsu", item_info["kitsu_id"]) in id_map:
            resolved = id_map[("kitsu", item_info["kitsu_id"])]
        elif item_info["mal_id"] and ("mal", item_info["mal_id"]) in id_map:
            resolved = id_map[("mal", item_info["mal_id"])]
        elif item_info["anilist_id"] and ("anilist", item_info["anilist_id"]) in id_map:
            resolved = id_map[("anilist", item_info["anilist_id"])]
        elif item_info["simkl_id"] and ("simkl", item_info["simkl_id"]) in id_map:
            resolved = id_map[("simkl", item_info["simkl_id"])]

        if resolved:
            if not item_info["imdb_id"] and resolved.get("imdb_id"):
                item_info["imdb_id"] = resolved["imdb_id"]
                known_imdb.add(resolved["imdb_id"])
            if not item_info["anilist_id"] and resolved.get("anilist_id"):
                item_info["anilist_id"] = resolved["anilist_id"]
                known_al.add(resolved["anilist_id"])
            if not item_info["mal_id"] and resolved.get("mal_id"):
                item_info["mal_id"] = resolved["mal_id"]
                known_mal.add(resolved["mal_id"])
            if not item_info["kitsu_id"] and resolved.get("kitsu_id"):
                item_info["kitsu_id"] = resolved["kitsu_id"]
                known_kitsu.add(resolved["kitsu_id"])
            if not item_info["simkl_id"] and resolved.get("simkl_id"):
                item_info["simkl_id"] = resolved["simkl_id"]
                known_simkl.add(resolved["simkl_id"])
            if not item_info.get("tvdb_id") and resolved.get("tvdb_id"):
                item_info["tvdb_id"] = resolved["tvdb_id"]
            if patterns:
                item_info["tmdb_id"] = tmdb_from_mapping(
                    resolved, is_movie=item_info["meta"].get("type") == "movie"
                )
            if use_season_backdrops and "fribb_season" in item_info:
                item_info["tmdb_tv_id"] = tmdb_from_mapping(resolved, is_movie=False)

    # 3. Bulk fetch cached rich metadata (AniZip, Cinemeta, Kitsu, Fanart)
    sequel_tvdb_ids = {item["fribb_season"][0] for item in extracted_items if "fribb_season" in item}
    from app.services.tmdb_images import has_credentials as tmdb_has_credentials, read_tmdb_images_cache

    tmdb_creds = use_season_backdrops and tmdb_has_credentials()
    sequel_tmdb_ids = {
        item["tmdb_tv_id"] for item in extracted_items if "fribb_season" in item and item.get("tmdb_tv_id")
    }
    tmdb_images_by_id = read_tmdb_images_cache(sequel_tmdb_ids) if (tmdb_creds and sequel_tmdb_ids) else {}
    sequel_tmdb_warm = (
        [tid for tid in sorted(sequel_tmdb_ids) if tid not in tmdb_images_by_id][:25]
        if (tmdb_creds and sequel_tmdb_ids)
        else []
    )
    anizp_by_key = {}
    anizp_keys = [f"al_{a}" for a in known_al if a] + [f"mal_{m}" for m in known_mal if m]
    if anizp_keys:
        try:
            anizp_proj = {"key": 1, "data.images": 1, "data.mappings.thetvdb_id": 1, "data.mappings.imdb_id": 1, "_id": 0}
            if sequel_tvdb_ids:
                anizp_proj["data.episodes.1.image"] = 1
            for doc in db.anizp_meta_cache.find({"key": {"$in": anizp_keys}}, anizp_proj):
                if doc.get("key") and doc.get("data") is not None:
                    anizp_by_key[doc["key"]] = doc["data"]
        except Exception as e:
            logger.error("enrich_catalog_metas_artwork: anizp_meta_cache query failed: %s", type(e).__name__)

    sequel_cache_keys = [{"kind": "tv", "ext_id": tvdb_id} for tvdb_id in sorted(sequel_tvdb_ids)]
    fanart_by_key = {}
    sequel_fanart_warm = []
    missing_for_fanart = []
    fanart_or = sequel_cache_keys.copy()
    if backdrop_pref == "fanarttv":
        for it in extracted_items:
            aid = it["anilist_id"]
            mid = it["mal_id"]
            anizp = (anizp_by_key.get(f"al_{aid}") if aid else None) or (anizp_by_key.get(f"mal_{mid}") if mid else None) or {}
            if not it.get("tvdb_id") and anizp:
                tvid = anizp.get("mappings", {}).get("thetvdb_id")
                if tvid:
                    it["tvdb_id"] = str(tvid)
            if not it.get("imdb_id") and anizp:
                imid = clean_imdb_id(anizp.get("mappings", {}).get("imdb_id"))
                if imid:
                    it["imdb_id"] = str(imid)
            t_id = it.get("tvdb_id")
            im_id = it.get("imdb_id")
            m_type = (it.get("meta", {}).get("type") or "").lower()
            if m_type == "movie" and im_id:
                fanart_or.append({"kind": "movies", "ext_id": str(im_id)})
            elif t_id:
                fanart_or.append({"kind": "tv", "ext_id": str(t_id)})
            elif im_id:
                fanart_or.append({"kind": "movies", "ext_id": str(im_id)})
    if fanart_or:
        try:
            fanart_proj = {"kind": 1, "ext_id": 1, "data": 1, "_id": 0}
            for doc in db.fanart_meta_cache.find({"$or": fanart_or}, fanart_proj):
                k_kind = doc.get("kind")
                k_ext = doc.get("ext_id")
                # Cached misses ({}) count as cached so they are not re-queued for warming every request
                if k_kind and k_ext:
                    fanart_by_key[f"{k_kind}_{k_ext}"] = doc.get("data") or {}
            if sequel_tvdb_ids and (Config.FANART_API_KEY or "").strip():
                sequel_fanart_warm = [
                    ("tv", tvdb_id, None)
                    for tvdb_id in sorted(sequel_tvdb_ids)
                    if f"tv_{tvdb_id}" not in fanart_by_key
                ][:10]
        except Exception as e:
            logger.error("enrich_catalog_metas_artwork: fanart_meta_cache query failed: %s", type(e).__name__)

    tvdb_by_key = {}
    missing_for_tvdb = []
    if backdrop_pref == "tvdb":
        tvdb_or = sequel_cache_keys.copy()
        for it in extracted_items:
            aid = it["anilist_id"]
            mid = it["mal_id"]
            anizp = (anizp_by_key.get(f"al_{aid}") if aid else None) or (anizp_by_key.get(f"mal_{mid}") if mid else None) or {}
            if not it.get("tvdb_id") and anizp:
                tvid = anizp.get("mappings", {}).get("thetvdb_id")
                if tvid:
                    it["tvdb_id"] = str(tvid)
            if not it.get("imdb_id") and anizp:
                imid = clean_imdb_id(anizp.get("mappings", {}).get("imdb_id"))
                if imid:
                    it["imdb_id"] = str(imid)
            t_id = it.get("tvdb_id")
            im_id = it.get("imdb_id")
            m_type = (it.get("meta", {}).get("type") or "").lower()
            if m_type == "movie" and im_id:
                tvdb_or.append({"kind": "movies", "ext_id": str(im_id)})
            elif t_id:
                tvdb_or.append({"kind": "tv", "ext_id": str(t_id)})
            elif im_id:
                tvdb_or.append({"kind": "movies", "ext_id": str(im_id)})
        if tvdb_or:
            try:
                tvdb_proj = {"kind": 1, "ext_id": 1, "data": 1, "_id": 0}
                for doc in db.tvdb_meta_cache.find({"$or": tvdb_or}, tvdb_proj):
                    k_kind = doc.get("kind")
                    k_ext = doc.get("ext_id")
                    # Cached misses ([]) count as cached so they are not re-queued for warming every request
                    if k_kind and k_ext:
                        tvdb_by_key[f"{k_kind}_{k_ext}"] = doc.get("data") if doc.get("data") is not None else []
            except Exception as e:
                logger.error("enrich_catalog_metas_artwork: tvdb_meta_cache query failed: %s", type(e).__name__)

    cinemeta_by_imdb = {}
    if known_imdb:
        try:
            cinemeta_proj = {"imdb_id": 1, "data.background": 1, "data.logo": 1, "_id": 0}
            for doc in db.cinemeta_meta_cache.find({"imdb_id": {"$in": list(known_imdb)}}, cinemeta_proj):
                if doc.get("imdb_id") and doc.get("data"):
                    cinemeta_by_imdb[doc["imdb_id"]] = doc["data"]
        except Exception as e:
            logger.error("enrich_catalog_metas_artwork: cinemeta_meta_cache query failed: %s", type(e).__name__)

    kitsu_by_id = {}
    kitsu_cover_ids = known_kitsu | {item["fribb_season"][2] for item in extracted_items if "fribb_season" in item}
    if kitsu_cover_ids:
        try:
            kitsu_proj = {"kitsu_id": 1, "data.data.attributes.coverImage": 1, "_id": 0}
            for doc in db.kitsu_meta_cache.find({"kitsu_id": {"$in": list(kitsu_cover_ids)}}, kitsu_proj):
                if doc.get("kitsu_id") and doc.get("data"):
                    kitsu_by_id[doc["kitsu_id"]] = doc["data"]
        except Exception as e:
            logger.error("enrich_catalog_metas_artwork: kitsu_meta_cache query failed: %s", type(e).__name__)

    # 4. Resolve Background and Logo for each item
    for index, item_info in enumerate(extracted_items):
        m = item_info["meta"]
        _poster = m.get("poster")
        poster_url = _poster if isinstance(_poster, str) else ""
        aid = item_info["anilist_id"]
        mid = item_info["mal_id"]
        kid = item_info["kitsu_id"]
        imdb_id = item_info["imdb_id"]

        # AniZip artwork
        anizp_al = anizp_by_key.get(f"al_{aid}") if aid else None
        anizp_mal = anizp_by_key.get(f"mal_{mid}") if mid else None
        anizp_data = anizp_al or anizp_mal or {}
        tvdb_fanart = None
        anizp_logo = None
        if anizp_data:
            for img in anizp_data.get("images", []):
                ctype = img.get("coverType")
                url = img.get("url") or ""
                if ctype == "Fanart" and not tvdb_fanart:
                    tvdb_fanart = url
                elif ctype in ["Clearlogo", "Logo"] and not anizp_logo:
                    if "/icons/" not in url and "/icon/" not in url:
                        anizp_logo = url
            if not imdb_id:
                imdb_id = clean_imdb_id(anizp_data.get("mappings", {}).get("imdb_id"))

        # Cinemeta artwork
        cinemeta_data = cinemeta_by_imdb.get(imdb_id) if imdb_id else {}
        cinemeta_bg = cinemeta_data.get("background") if cinemeta_data else None
        cinemeta_logo = cinemeta_data.get("logo") if cinemeta_data else None

        # Kitsu cover (16:9 banner)
        kitsu_cover = None
        item_cover = m.get("coverImage")
        if isinstance(item_cover, dict):
            kitsu_cover = item_cover.get("original") or item_cover.get("large") or item_cover.get("medium")
        elif isinstance(item_cover, str) and item_cover:
            kitsu_cover = item_cover
        if not kitsu_cover and m.get("kitsu_cover"):
            kitsu_cover = m.get("kitsu_cover")
        if not kitsu_cover and kid and kid in kitsu_by_id:
            kitsu_cover = _cached_kitsu_cover(kitsu_by_id[kid])

        if "fribb_season" in item_info:
            clean_poster = m.get("clean_poster")
            disallow = tuple(url.strip() for url in (poster_url, clean_poster) if isinstance(url, str))
            override = _pick_sequel_backdrop(
                item_info,
                fanart_by_key,
                kitsu_by_id,
                tvdb_by_key,
                (anizp_al, anizp_mal),
                backdrop_pref,
                disallow,
                tmdb_images=tmdb_images_by_id,
            )
            if override:
                landscape_overrides[index] = override

        # Simkl fanart (16:9 widescreen)
        simkl_fanart = m.get("fanart") or m.get("simkl_fanart")
        if isinstance(simkl_fanart, list):
            simkl_fanart = next((u for u in simkl_fanart if isinstance(u, str) and u), None) or (simkl_fanart[0] if simkl_fanart else None)
        if simkl_fanart and not isinstance(simkl_fanart, str):
            simkl_fanart = None
        elif simkl_fanart and not simkl_fanart.startswith("http"):
            simkl_fanart = f"https://simkl.in/fanart/{simkl_fanart}_medium.jpg"

        # Metahub artwork (fallback using IMDB ID)
        metahub_bg = f"https://images.metahub.space/background/medium/{imdb_id}/img" if imdb_id else None
        metahub_logo = f"https://images.metahub.space/logo/medium/{imdb_id}/img" if imdb_id else None

        # Existing background / bannerImage on item
        item_bg = m.get("background") or m.get("bannerImage")
        anilist_banner = None
        if item_bg and not isinstance(item_bg, str):
            item_bg = None
        elif item_bg and isinstance(poster_url, str) and item_bg.strip() == poster_url.strip():
            item_bg = None
            m.pop("background", None)
        elif item_bg and ("/media/anime/banner/" in item_bg or "s4.anilist.co" in item_bg):
            # Ultra-wide AniList banners (1900x400) crop badly in 16:9 cards: only keep a real banner
            # as a last resort for titles with no other wide artwork (PVs, shorts, announced shows)
            if "/banner/" in item_bg:
                anilist_banner = item_bg
            item_bg = None
            m.pop("background", None)

        # Fanart.tv artwork
        fanarttv_bg = None
        if backdrop_pref == "fanarttv":
            from app.services.fanart import pick_fanart_background
            m_type = (m.get("type") or "").lower()
            tv_id = item_info.get("tvdb_id")
            f_kind = "movies" if m_type == "movie" and imdb_id else ("tv" if tv_id else ("movies" if imdb_id else None))
            f_ext = imdb_id if f_kind == "movies" else (tv_id if f_kind == "tv" else None)
            if f_kind and f_ext:
                f_key = f"{f_kind}_{f_ext}"
                if f_key in fanart_by_key:
                    fanarttv_bg = pick_fanart_background(fanart_by_key[f_key])
                else:
                    user_fanart_key = user.get("fanart_personal_key") if user else None
                    missing_for_fanart.append((f_kind, f_ext, user_fanart_key))

        # TheTVDB v4 artwork
        tvdb_api_bg = None
        if backdrop_pref == "tvdb":
            from app.services.tvdb import pick_tvdb_background
            m_type = (m.get("type") or "").lower()
            tv_id = item_info.get("tvdb_id")
            t_kind = "movies" if m_type == "movie" and imdb_id else ("tv" if tv_id else ("movies" if imdb_id else None))
            t_ext = imdb_id if t_kind == "movies" else (tv_id if t_kind == "tv" else None)
            if t_kind and t_ext:
                t_key = f"{t_kind}_{t_ext}"
                if t_key in tvdb_by_key:
                    tvdb_api_bg = pick_tvdb_background(tvdb_by_key[t_key])
                else:
                    missing_for_tvdb.append((t_kind, t_ext))

        # --- Resolve Background ---
        chosen_bg = pick_backdrop(
            backdrop_pref,
            sources={
                "fanarttv": fanarttv_bg,
                "cinemeta": cinemeta_bg,
                "tvdb": tvdb_api_bg or tvdb_fanart,
                "kitsu": kitsu_cover,
            },
            extras=[item_bg, simkl_fanart, metahub_bg, anilist_banner],
            disallow=poster_url,
        )

        if chosen_bg:
            m["background"] = chosen_bg

        # --- Resolve Logo ---
        logo_candidates = [m.get("logo"), anizp_logo, cinemeta_logo, metahub_logo]
        chosen_logo = None
        for cand in logo_candidates:
            if cand and isinstance(cand, str) and cand.strip():
                chosen_logo = cand.strip()
                break

        if chosen_logo:
            m["logo"] = chosen_logo

        if patterns:
            values = {
                **{field: item_info.get(field) for field in (*_ENTRY_ID_FIELDS, "imdb_id", "tvdb_id", "tmdb_id")},
                "season": entry_art_season(
                    item_info.get("art_season"), str(m.get("name") or ""), is_movie=m.get("type") == "movie",
                ),
            }
            pattern_urls[index] = {
                name: url for name, pattern in patterns.items()
                if (url := fill_art_pattern(pattern, values))
            }

    # 5. Background-warm missing AniZip metadata so subsequent requests have Clearlogo & Fanart
    missing_for_anizp = []
    for item_info in extracted_items:
        aid = item_info["anilist_id"]
        mid = item_info["mal_id"]
        if (aid and f"al_{aid}" not in anizp_by_key) or (mid and f"mal_{mid}" not in anizp_by_key):
            missing_for_anizp.append(item_info)

    if missing_for_anizp:
        try:
            anizip_batch = missing_for_anizp[:25]
            _schedule_bg(lambda: bg_warm_anizip(anizip_batch))
        except (RuntimeError, Exception):
            pass

    if sequel_fanart_warm or missing_for_fanart:
        try:
            from app.services.fanart import bg_warm_fanart
            unique_missing = {(kind, ext_id): (kind, ext_id, key) for kind, ext_id, key in sequel_fanart_warm}
            for kind, ext_id, key in missing_for_fanart:
                unique_missing.setdefault((kind, ext_id), (kind, ext_id, key))
            fanart_batch = list(unique_missing.values())[:25]
            _schedule_bg(lambda: bg_warm_fanart(fanart_batch))
        except (RuntimeError, Exception):
            pass

    if missing_for_tvdb:
        try:
            from app.services.tvdb import bg_warm_tvdb
            unique_tvdb = list(dict.fromkeys(missing_for_tvdb))
            tvdb_batch = unique_tvdb[:25]
            _schedule_bg(lambda: bg_warm_tvdb(tvdb_batch))
        except (RuntimeError, Exception):
            pass

    if sequel_tmdb_warm:
        try:
            from app.services.tmdb_images import bg_warm_tmdb_images
            tmdb_batch = sequel_tmdb_warm[:25]
            _schedule_bg(lambda: bg_warm_tmdb_images(tmdb_batch))
        except (RuntimeError, Exception):
            pass

    return landscape_overrides


async def bg_warm_anizip(item_infos: list[dict]):
    """Background task to fetch and cache AniZip metadata for items missing from anizp_meta_cache."""
    import asyncio

    from app.routes.meta import fetch_anizp_metadata

    sem = asyncio.Semaphore(5)

    async def fetch_one(info):
        aid = info.get("anilist_id")
        mid = info.get("mal_id")
        if not aid and not mid:
            return
        async with sem:
            try:
                await fetch_anizp_metadata(anilist_id=aid, mal_id=mid)
            except Exception:
                pass

    tasks = [fetch_one(info) for info in item_infos]
    await asyncio.gather(*tasks, return_exceptions=True)



import asyncio
import time
import urllib.parse
from datetime import UTC, datetime, timedelta

from quart import Blueprint, has_request_context, request

from app.lib.addon_url import meta_request_manifest_url
from app.lib.episode_release import as_utc
from app.lib.id_resolver import resolve, resolve_anilist_to_kitsu, resolve_mal_to_kitsu, resolve_simkl_to_kitsu
from app.lib.log import get_logger
from app.lib.meta_providers import get_effective_meta_providers
from app.routes.install_access import (
    SIMKL_PAUSED_NOTICE_ID,
    is_notice_id,
    notice_meta,
    resolve_install,
    simkl_paused_meta,
)
from app.routes.utils import is_valid_user_id, rate_limit, respond_with
from app.services.animeschedule import get_episode_schedule
from app.services.episode_skip import effective_skip_options
from app.services.filler_list import get_afl_episode_types
from app.services.show_details import (
    get_kitsu_cast,
    get_mal_cast,
    get_show_details,
    normalize_cast_source,
)
from app.services.spoiler_protection import (
    apply_spoiler_protection,
    normalize_spoiler_protection,
    should_protect_spoilers,
)
from config import Config, kitsu_login_enabled

from .fetchers import (
    _stale_fetches,
    apply_metadata_provider_override,
    apply_provider_overrides,
    clean_imdb_id,
    fetch_anizp_metadata,
    fetch_cinemeta_metadata,
    fetch_kitsu_meta,
    fetch_provider_overrides,
    resolve_external_ids,
)
from .headers import (
    _normalize_total_episodes,
    build_expired_trackers_notice,
    build_filler_arc_header,
    build_next_airing_header,
    build_user_status_header,
    lookup_kitsu_status,
    resolve_user_status,
)
from .stremio import is_root_tvdb_entry, map_kitsu_to_stremio

logger = get_logger("meta")


meta_bp = Blueprint("meta", __name__)

_KITSU_ID_TIMEOUT = 4.0
_KITSU_META_TIMEOUT = 8.0

# Strong references for shielded upstream fetches that outlive a timed-out request
_keep_alive: set[asyncio.Future] = set()


def _finish_keep_alive(task: asyncio.Future) -> None:
    """Release a background task reference and consume any late exception so asyncio stays quiet."""
    _keep_alive.discard(task)
    if not task.cancelled():
        try:
            task.exception()
        except Exception:
            pass


async def anilist_english_title(kitsu_id, show_details) -> str | None:
    """English show title from AniList: the details already fetched, else the cache catalog rows share.

    AniZip's English titles are user-style labels for sequels ("gintama4", "Show (2026)") and are
    never used. Makes no extra network call.
    """
    from app.services.english_titles import read_english_titles_cache, save_english_title

    title = show_details.get("english_title") if isinstance(show_details, dict) else None
    if title:
        await asyncio.to_thread(save_english_title, kitsu_id, title)
        return title
    return (await asyncio.to_thread(read_english_titles_cache, [kitsu_id])).get(str(kitsu_id))


@meta_bp.route("/meta/<string:meta_type>/<string:meta_id>.json")
@rate_limit(limit=120, period_seconds=60)
async def handle_root_meta(meta_type: str, meta_id: str):
    return await respond_with({"meta": {}})


@meta_bp.route("/<user_id>/meta/<string:meta_type>/<string:meta_id>.json")
# Nuvio fetches the page of every watched series (2 at a time, per device) to draw its "fully watched"
# badges, so a big history on two devices passes a few hundred pages a minute. Pages come from cache.
@rate_limit(limit=600, period_seconds=60)
async def handle_meta(user_id: str, meta_type: str, meta_id: str):
    meta_id = urllib.parse.unquote(meta_id)
    if meta_type not in ["anime", "series", "movie"]:
        return await respond_with({"meta": {}})

    if not is_valid_user_id(user_id):
        return await respond_with({"meta": {}})

    access = resolve_install(user_id)
    if not access:
        logger.warning("Meta request: Unknown user")
        return await respond_with({"meta": {}})

    if access.has_notice and is_notice_id(meta_id):
        response = await respond_with({"meta": notice_meta(access, meta_id) or {}})
        response.headers["Cache-Control"] = "no-store"
        return response
    if meta_id == SIMKL_PAUSED_NOTICE_ID:
        from app.services.db.tokens import simkl_pause_until

        pause_until = simkl_pause_until(str(access.user.get("uid") or user_id))
        response = await respond_with({"meta": simkl_paused_meta(pause_until)})
        response.headers["Cache-Control"] = "no-store"
        return response
    if access.notice_only:
        return await respond_with({"meta": {}})

    user = access.user
    deadline = time.monotonic() + 2.8

    def _budget(cap: float) -> float:
        return max(0.2, min(cap, deadline - time.monotonic()))

    # Set when any upstream timed out: the response is then partial, so Stremio must not keep it for a day
    degraded = False

    async def _shielded(coro, timeout: float):
        """Wait up to `timeout` without cancelling the fetch, so a slow upstream still fills its cache for the next request."""
        task = asyncio.ensure_future(coro)
        _keep_alive.add(task)
        task.add_done_callback(_finish_keep_alive)
        return await asyncio.wait_for(asyncio.shield(task), timeout=timeout)

    # Strip prefixes and get kitsu id
    kitsu_id = None
    anilist_id = None
    mal_id = None
    simkl_id = None

    def _is_valid_positive_id(raw_id: str) -> bool:
        return bool(raw_id) and len(raw_id) <= 12 and raw_id.isascii() and raw_id.isdigit() and int(raw_id) > 0

    try:
        if meta_id.startswith(("mal:", "mal-", "mal_")):
            mal_id = meta_id[4:]
            if not _is_valid_positive_id(mal_id):
                return await respond_with({"meta": {}})
            kitsu_id = await _shielded(resolve_mal_to_kitsu(mal_id), _KITSU_ID_TIMEOUT)
        elif meta_id.startswith(("anilist:", "anilist-", "anilist_")):
            anilist_id = meta_id[8:]
            if not _is_valid_positive_id(anilist_id):
                return await respond_with({"meta": {}})
            kitsu_id = await _shielded(resolve_anilist_to_kitsu(anilist_id), _KITSU_ID_TIMEOUT)
        elif meta_id.startswith(("simkl:", "simkl-", "simkl_")):
            simkl_id = meta_id[6:]
            if not _is_valid_positive_id(simkl_id):
                return await respond_with({"meta": {}})
            kitsu_id = await _shielded(resolve_simkl_to_kitsu(simkl_id), _KITSU_ID_TIMEOUT)
        elif meta_id.startswith(("kitsu:", "kitsu-", "kitsu_")):
            kitsu_id = meta_id[6:]
            if not _is_valid_positive_id(kitsu_id):
                return await respond_with({"meta": {}})
    except TimeoutError:
        logger.warning("Timed out resolving Kitsu ID for meta_id=%s", meta_id)
        kitsu_id = None

    if not kitsu_id:
        if mal_id or anilist_id:
            from .fallback import build_fallback_meta

            try:
                fallback = await _shielded(
                    build_fallback_meta(
                        meta_id,
                        mal_id=mal_id,
                        anilist_id=anilist_id,
                        title_language=(user or {}).get("title_language", "english"),
                        hide_adult=bool((user or {}).get("hide_nsfw", True)),
                    ),
                    _budget(2.5),
                )
            except TimeoutError:
                logger.warning("Timed out building fallback meta for meta_id=%s", meta_id)
                fallback = None
            if fallback:
                # Short cache: once Kitsu adds the title, the full page takes over.
                return await respond_with({"meta": fallback}, max_age=3600, stale_while_revalidate=3600)
        logger.warning("Could not map meta_id=%s to Kitsu ID", meta_id)
        return await respond_with({"meta": {}})

    async def fetch_mapped_metadata():
        partial = False
        try:
            resolved_mal, resolved_anilist = await _shielded(resolve(kitsu_id), _budget(1.5))
        except TimeoutError:
            logger.warning("Timed out resolving mapped IDs for kitsu_id=%s", kitsu_id)
            resolved_mal, resolved_anilist = None, None
            partial = True
        mapped_mal = mal_id or resolved_mal
        mapped_anilist = anilist_id or resolved_anilist

        anizp_data = {}
        if mapped_anilist or mapped_mal:
            try:
                anizp_data = await _shielded(
                    fetch_anizp_metadata(anilist_id=mapped_anilist, mal_id=mapped_mal), _budget(1.4)
                )
            except TimeoutError:
                partial = True
            except Exception:
                logger.debug("Unable to fetch AniZip metadata for kitsu_id=%s", kitsu_id, exc_info=True)
        return mapped_mal, mapped_anilist, anizp_data, partial

    allow_nsfw = kitsu_login_enabled() and not (user.get("hide_nsfw", True) if user else True)
    imdb_id = None
    stale_flags = {"kitsu": False, "anizp": False}
    stale_token = _stale_fetches.set(stale_flags)
    try:
        # The required Kitsu fetch may need an authenticated retry. Run enrichment alongside it
        # and keep enrichment on its shorter budget so it cannot consume Kitsu's time.
        kitsu_result, mapped_result = await asyncio.gather(
            asyncio.wait_for(fetch_kitsu_meta(kitsu_id, allow_nsfw=allow_nsfw), timeout=_KITSU_META_TIMEOUT),
            fetch_mapped_metadata(),
            return_exceptions=True,
        )
        if isinstance(kitsu_result, TimeoutError):
            logger.warning("Timed out fetching Kitsu metadata for kitsu_id=%s", kitsu_id)
        kitsu_data = kitsu_result if not isinstance(kitsu_result, Exception) else {}
        if isinstance(mapped_result, Exception):
            anizp_data = {}
            degraded = True
        else:
            mal_id, anilist_id, anizp_data, degraded = mapped_result

        if not kitsu_data:
            return await respond_with({"meta": {}})

        k_data = kitsu_data.get("data") or {} if isinstance(kitsu_data, dict) else {}
        k_attrs = k_data.get("attributes") or {} if isinstance(k_data, dict) else {}
        k_status = (k_attrs.get("status") or "").lower()
        is_releasing = k_status in ["current", "releasing", "unreleased", "not_yet_released"]
        subtype = (k_attrs.get("subtype") or "tv").lower()
        media_type = "movie" if subtype == "movie" else "series"

        art_patterns = {
            name: user[f"custom_{name}_pattern"]
            for name in ("background", "logo", "thumbnail")
            if user.get(f"custom_{name}_pattern")
        }
        art_ids = {}
        imdb_id, tvdb_id, simkl_id, is_movie = resolve_external_ids(
            kitsu_id,
            anizp_data,
            subtype,
            simkl_id=simkl_id,
            mal_id=mal_id,
            anilist_id=anilist_id,
            **({"art_ids": art_ids} if art_patterns else {}),
        )
        if imdb_id and not (isinstance(anizp_data, dict) and clean_imdb_id((anizp_data.get("mappings") or {}).get("imdb_id"))):
            if not isinstance(anizp_data, dict):
                anizp_data = {}
            if "mappings" not in anizp_data or not isinstance(anizp_data["mappings"], dict):
                anizp_data["mappings"] = {}
            anizp_data["mappings"]["imdb_id"] = imdb_id

        show_filler = user.get("show_filler_tags", False) if user else False
        show_recap = user.get("show_recap_tags", False) if user else False
        # Same switches as the Stremio watched push, so checkmark positions match the list shown,
        # including installs not yet reinstalled after Catalog only was turned on.
        episode_skips = effective_skip_options(user)
        spoiler_mode = normalize_spoiler_protection(user.get("spoiler_protection") if user else None)
        show_watched = user.get("show_watched_tags", False) if user else False
        need_progress = bool(show_watched or show_filler or spoiler_mode != "off")
        show_tracking = user.get("show_tracking_in_synopsis", False) if user else False
        show_airing = user.get("show_airing_in_synopsis", False) if user else False
        watched_progress = 0
        canonical_total_episodes = None
        kitsu_tracking = {"kitsu_id": kitsu_id} if kitsu_id and user and user.get("kitsu_link_id") else {}
        cached_status = None
        if user_id:
            from app.services.db import get_user_anime_meta_status, get_user_watch_progress

            cached_status = get_user_anime_meta_status(
                user_id, mal_id=mal_id, anilist_id=anilist_id, simkl_id=simkl_id, **kitsu_tracking,
            )
            if cached_status:
                if need_progress:
                    watched_progress = cached_status.get("progress") or 0
                canonical_total_episodes = _normalize_total_episodes(cached_status.get("total_episodes"))
            elif need_progress:
                watched_progress = get_user_watch_progress(
                    user_id, mal_id=mal_id, anilist_id=anilist_id, simkl_id=simkl_id, **kitsu_tracking,
                )

        # Run live status lookups concurrently with enrichment so slow trackers cannot starve the
        # metadata budget, then resolve the result before episodes are mapped.
        user_status_hdr = None
        need_status_task = bool(user_id and (show_tracking or (not cached_status and kitsu_tracking and need_progress)))

        async def _fetch_user_status():
            prog = watched_progress
            total_eps = canonical_total_episodes
            if show_tracking:
                hdr, chosen, failed = await resolve_user_status(
                    user, user_id, mal_id=mal_id, anilist_id=anilist_id, simkl_id=simkl_id, **kitsu_tracking,
                )
                if chosen:
                    if need_progress:
                        prog = chosen.get("progress") or 0
                    total_eps = _normalize_total_episodes(chosen.get("total_episodes"))
                return hdr, prog, total_eps, failed
            failures = []
            if not cached_status and kitsu_tracking and need_progress:
                status_info = await lookup_kitsu_status(user, kitsu_id, on_failure=lambda: failures.append(True))
                if status_info:
                    prog = status_info.get("progress") or 0
                    total_eps = _normalize_total_episodes(status_info.get("total_episodes"))
            return None, prog, total_eps, bool(failures)

        title_lang = user.get("title_language", "english") if user else "english"
        effective_provs = get_effective_meta_providers(user)
        metadata_language = effective_provs.get("language", "eng")
        synopsis_prov = effective_provs.get("synopsis", "kitsu")
        episodes_prov = effective_provs.get("episodes", "anizp")
        poster_prov = effective_provs.get("poster", "anilist")
        backdrop_prov = effective_provs.get("backdrop", "cinemeta")

        ext_kind = "movies" if is_movie and imdb_id else ("tv" if tvdb_id else ("movies" if imdb_id else None))
        ext_id = imdb_id if ext_kind == "movies" else tvdb_id

        # Movies only resolve through IMDb: AniZip's thetvdb_id on a movie is its parent series (e.g. Mugen Train)
        if is_movie:
            tvdb_entity_kind, tvdb_entity_id = ("movies", imdb_id) if imdb_id else (None, None)
        else:
            tvdb_entity_kind, tvdb_entity_id = ext_kind, ext_id

        # TVDB translations are show-level: only apply them to the entry that starts the show, never to sequels/split cours
        need_tvdb_translation = (
            (metadata_language != "eng" or synopsis_prov == "tvdb")
            and bool(tvdb_entity_id)
            and is_root_tvdb_entry(subtype, (anizp_data or {}).get("episodes") or {}, k_attrs)
        )
        need_tvdb_posters = (poster_prov == "tvdb") and bool(tvdb_entity_id)
        anizp_has_episodes = bool((anizp_data or {}).get("episodes")) if isinstance(anizp_data, dict) else False
        need_tvdb_episodes = (not is_movie) and bool(tvdb_id) and (
            metadata_language != "eng" or episodes_prov == "tvdb" or not anizp_has_episodes
        )

        async def _noop(default):
            return default

        if imdb_id:
            cinemeta_coro = asyncio.wait_for(fetch_cinemeta_metadata(imdb_id, media_type, is_releasing=is_releasing), timeout=_budget(3.0))
        else:
            cinemeta_coro = _noop({})

        if backdrop_prov == "fanarttv" and ext_kind and ext_id:
            from app.services.fanart import fetch_fanart

            client_key = user.get("fanart_personal_key") if user else None
            fanart_coro = asyncio.wait_for(fetch_fanart(ext_kind, ext_id, client_key=client_key), timeout=_budget(2.5))
        else:
            fanart_coro = _noop({})

        if backdrop_prov == "tvdb" and ext_kind and ext_id:
            from app.services.tvdb import fetch_tvdb_artworks

            tvdb_art_coro = asyncio.wait_for(fetch_tvdb_artworks(ext_kind, ext_id), timeout=_budget(2.5))
        else:
            tvdb_art_coro = _noop([])

        if need_tvdb_translation:
            from app.services.tvdb import fetch_tvdb_translation

            tvdb_trans_coro = asyncio.wait_for(
                fetch_tvdb_translation(tvdb_entity_kind, tvdb_entity_id, metadata_language, is_releasing=is_releasing),
                timeout=_budget(2.5),
            )
        else:
            tvdb_trans_coro = _noop({})

        if need_tvdb_posters:
            from app.services.tvdb import fetch_tvdb_posters

            tvdb_posters_coro = asyncio.wait_for(
                fetch_tvdb_posters(tvdb_entity_kind, tvdb_entity_id, is_releasing=is_releasing),
                timeout=_budget(2.5),
            )
        else:
            tvdb_posters_coro = _noop({})

        if need_tvdb_episodes:
            from app.services.tvdb import fetch_tvdb_episodes

            tvdb_eps_coro = asyncio.wait_for(
                fetch_tvdb_episodes(tvdb_id, metadata_language, is_releasing=is_releasing),
                timeout=_budget(3.0),
            )
        else:
            tvdb_eps_coro = _noop([])

        overrides_coro = asyncio.wait_for(
            fetch_provider_overrides(user, mal_id, anilist_id, show_airing=show_airing),
            timeout=_budget(3.0),
        )

        cast_source = normalize_cast_source(user.get("cast_source") if user else None)
        transport_url = (
            meta_request_manifest_url(user, user_id, request.host if has_request_context() else None)
            if user
            else None
        )
        # AniList details back the genre, studio and people links, so they are always fetched.
        need_al_details = bool(anilist_id or mal_id)
        need_mal_cast = bool(mal_id) and cast_source == "mal"
        need_kitsu_cast = bool(kitsu_id) and cast_source == "kitsu"
        is_finished_show = k_status == "finished"

        details_coro = (
            asyncio.wait_for(get_show_details(anilist_id, mal_id), timeout=_budget(2.5))
            if need_al_details
            else _noop(None)
        )
        mal_cast_coro = (
            asyncio.wait_for(get_mal_cast(mal_id, is_finished=is_finished_show), timeout=_budget(2.5))
            if need_mal_cast
            else _noop(None)
        )
        kitsu_cast_coro = (
            asyncio.wait_for(get_kitsu_cast(kitsu_id, is_finished=is_finished_show), timeout=_budget(2.5))
            if need_kitsu_cast
            else _noop(None)
        )

        status_coro = (
            _shielded(_fetch_user_status(), _budget(1.5))
            if need_status_task
            else _noop((None, watched_progress, canonical_total_episodes, False))
        )

        # Nuvio opens its person page from a TMDB person ID on each credit; fetch alongside other sources.
        from app.services.tmdb_credits import apply_person_ids, fetch_person_ids

        tmdb_credits_coro = fetch_person_ids(kitsu_id, is_movie, _budget(1.5))

        (
            cinemeta_res,
            fanart_res,
            tvdb_art_res,
            overrides_res,
            tvdb_trans_res,
            tvdb_posters_res,
            tvdb_eps_res,
            details_res,
            mal_cast_res,
            kitsu_cast_res,
            status_res,
            tmdb_credits_res,
        ) = await asyncio.gather(
            cinemeta_coro,
            fanart_coro,
            tvdb_art_coro,
            overrides_coro,
            tvdb_trans_coro,
            tvdb_posters_coro,
            tvdb_eps_coro,
            details_coro,
            mal_cast_coro,
            kitsu_cast_coro,
            status_coro,
            tmdb_credits_coro,
            return_exceptions=True,
        )
        if any(
            isinstance(r, TimeoutError)
            for r in (
                cinemeta_res, fanart_res, tvdb_art_res, overrides_res,
                tvdb_trans_res, tvdb_posters_res, tvdb_eps_res,
                details_res, mal_cast_res, kitsu_cast_res, status_res, tmdb_credits_res,
            )
        ):
            degraded = True

        if isinstance(status_res, Exception):
            logger.warning("Failed to fetch user status in handle_meta: %s", type(status_res).__name__)
            degraded = True
            user_status_hdr = None
        else:
            user_status_hdr, watched_progress, canonical_total_episodes, status_failed = status_res
            if status_failed:
                degraded = True

        show_details = details_res if isinstance(details_res, dict) else None
        if isinstance(show_details, dict) and show_details.get("degraded"):
            degraded = True
        if isinstance(kitsu_cast_res, dict) and kitsu_cast_res.get("degraded"):
            degraded = True
        cast_items = None
        if need_mal_cast and isinstance(mal_cast_res, list):
            cast_items = mal_cast_res
        elif need_kitsu_cast and isinstance(kitsu_cast_res, dict):
            cast_items = kitsu_cast_res.get("characters")

        if isinstance(cinemeta_res, Exception):
            logger.warning("Failed to fetch Cinemeta metadata in handle_meta: %s", type(cinemeta_res).__name__)
            cinemeta_data = {}
        else:
            cinemeta_data = cinemeta_res or {}

        if isinstance(fanart_res, Exception):
            logger.warning("Failed to fetch Fanart.tv metadata in handle_meta: %s", type(fanart_res).__name__)
            fanart_data = {}
        else:
            fanart_data = fanart_res or {}

        if isinstance(tvdb_art_res, Exception):
            logger.warning("Failed to fetch TheTVDB metadata in handle_meta: %s", type(tvdb_art_res).__name__)
            tvdb_data = []
        else:
            tvdb_data = tvdb_art_res or []

        if isinstance(overrides_res, Exception):
            logger.warning("Failed to fetch provider overrides in handle_meta: %s", type(overrides_res).__name__)
            mal_data_override, al_data_override = None, None
        else:
            mal_data_override, al_data_override = overrides_res

        if isinstance(tvdb_trans_res, Exception):
            logger.warning("Failed to fetch TheTVDB translation in handle_meta: %s", type(tvdb_trans_res).__name__)
            tvdb_translation = {}
        else:
            tvdb_translation = tvdb_trans_res if isinstance(tvdb_trans_res, dict) else {}

        if tvdb_translation and not is_root_tvdb_entry(
            subtype,
            (anizp_data or {}).get("episodes") or {},
            k_attrs,
            cinemeta_data=cinemeta_data,
        ):
            tvdb_translation = {}

        if isinstance(tvdb_posters_res, Exception):
            logger.warning("Failed to fetch TheTVDB posters in handle_meta: %s", type(tvdb_posters_res).__name__)
            tvdb_posters = {}
        else:
            tvdb_posters = tvdb_posters_res if isinstance(tvdb_posters_res, dict) else {}

        if isinstance(tvdb_eps_res, Exception):
            logger.warning("Failed to fetch TheTVDB episodes in handle_meta: %s", type(tvdb_eps_res).__name__)
            tvdb_episodes = []
        else:
            tvdb_episodes = tvdb_eps_res if isinstance(tvdb_eps_res, list) else []

        # ani.zip knows nothing about this entry: line its episodes up against TVDB as a last resort.
        tvdb_title_plan = None
        if tvdb_episodes and not anizp_has_episodes and not is_movie:
            from app.services.tvdb_title_fallback import build_tvdb_title_plan

            try:
                tvdb_title_plan = await asyncio.wait_for(
                    build_tvdb_title_plan(kitsu_id, k_attrs, tvdb_episodes), timeout=_budget(2.0)
                )
            except Exception as exc:
                logger.warning("TVDB title fallback skipped for %s: %s", kitsu_id, type(exc).__name__)

        schedule_eligible = bool(
            Config.ANIMESCHEDULE_TOKEN and mal_id and (
                k_status in {"current", "upcoming", "releasing", "unreleased", "not_yet_released"}
                or (al_data_override or {}).get("status") in {"RELEASING", "NOT_YET_RELEASED"}
            )
        )
        episode_schedule = await asyncio.to_thread(get_episode_schedule, mal_id) if schedule_eligible else []

        from app.services.tmdb_credits import tmdb_ref as _tmdb_ref
        from app.services.tmdb_images import (
            bg_warm_tmdb_images,
            has_credentials as tmdb_images_has_credentials,
            read_tmdb_logos_cache,
        )

        tmdb_image_ref = None
        if tmdb_images_has_credentials():
            raw_tmdb = art_ids.get("tmdb_id") if art_ids else None
            if raw_tmdb and str(raw_tmdb).strip().isdigit() and int(str(raw_tmdb).strip()) > 0:
                tmdb_image_ref = f"{'movie' if is_movie else 'tv'}:{str(raw_tmdb).strip()}"
            if not tmdb_image_ref:
                tmdb_image_ref = await asyncio.to_thread(_tmdb_ref, kitsu_id, is_movie)
            if not tmdb_image_ref and isinstance(anizp_data, dict):
                az_map = anizp_data.get("mappings") or {}
                if isinstance(az_map, dict):
                    az_tmdb = str(az_map.get("themoviedb_id") or "").strip()
                    az_type = str(az_map.get("type") or "").upper()
                    if az_tmdb.isdigit() and int(az_tmdb) > 0 and not (is_movie and az_type == "TV"):
                        tmdb_image_ref = f"{'movie' if is_movie else 'tv'}:{az_tmdb}"

        tmdb_logos = None
        if tmdb_image_ref:
            cached_logos = await asyncio.to_thread(read_tmdb_logos_cache, [tmdb_image_ref])
            if tmdb_image_ref in cached_logos:
                tmdb_logos = cached_logos[tmdb_image_ref]
            else:
                from app.lib.meta_providers import _schedule_bg

                _schedule_bg(lambda ref=tmdb_image_ref: bg_warm_tmdb_images([ref]))

        english_title = (
            await anilist_english_title(kitsu_id, show_details) if kitsu_id and title_lang == "english" else None
        )

        # Offload CPU-bound mapping to worker threads
        run_loop = asyncio.get_running_loop()
        pending_episode_flags = set()
        release_times: list[datetime] = []
        afl_types = None
        if mal_id and (show_filler or episode_skips.filler or episode_skips.mixed):
            afl_types = await asyncio.to_thread(get_afl_episode_types, mal_id)
        meta = await asyncio.to_thread(
            map_kitsu_to_stremio,
            kitsu_data,
            meta_id,
            anizp_data=anizp_data,
            mal_id=mal_id,
            show_filler_tags=show_filler,
            show_recap_tags=show_recap,
            pending_episode_flags=pending_episode_flags,
            afl_types=afl_types,
            episode_schedule=episode_schedule,
            release_times=release_times,
            show_details=show_details,
            cast_source=cast_source,
            cast_items=cast_items,
            mal_data=mal_data_override,
            show_page_links=True,
            transport_url=transport_url,
            skip_options=episode_skips,
            art_patterns=art_patterns,
            art_ids=art_ids,
            loop=run_loop,
            cinemeta_data=cinemeta_data,
            fanart_data=fanart_data,
            tvdb_data=tvdb_data,
            show_watched_tags=show_watched,
            watched_progress=watched_progress,
            canonical_total_episodes=canonical_total_episodes,
            title_language=title_lang,
            episodes_provider=episodes_prov,
            backdrop_provider=backdrop_prov,
            poster_provider=poster_prov,
            metadata_language=metadata_language,
            tvdb_translation=tvdb_translation,
            tvdb_posters=tvdb_posters,
            tvdb_episodes=tvdb_episodes,
            tvdb_title_plan=tvdb_title_plan,
            tmdb_logos=tmdb_logos,
            english_title=english_title,
        )

        # Apply user preferred Metadata Provider override (MAL / AniList with Kitsu fallback)
        preserve_localized_synopsis = bool(
            metadata_language != "eng" and tvdb_translation and (tvdb_translation.get("overview") or "").strip()
        )
        mal_data_override, al_data_override = apply_provider_overrides(
            meta,
            user,
            mal_data_override,
            al_data_override,
            preserve_localized_synopsis=preserve_localized_synopsis,
        )

        # Nuvio opens its person page from a TMDB person ID on each credit.
        from app.services.tmdb_credits import resolve_missing_person_ids

        if isinstance(tmdb_credits_res, Exception):
            degraded = True
        else:
            tmdb_people, tmdb_credits_ok = tmdb_credits_res
            if not tmdb_credits_ok:
                degraded = True
            apply_person_ids(meta, tmdb_people)
        if not await resolve_missing_person_ids(meta, _budget(1.5)):
            degraded = True

        # Sync single-video movie entry with final localized/provider title & overview
        if meta.get("type") == "movie" and meta.get("videos"):
            meta["videos"][0]["title"] = meta.get("name", meta["videos"][0].get("title"))
            meta["videos"][0]["overview"] = meta.get("description", meta["videos"][0].get("overview"))

        # Apply custom poster provider if configured
        if (user.get("poster_provider") and user.get("poster_provider") != "none") or user.get("rpdb_api_key"):
            from app.services.poster import get_poster_url

            meta["poster"] = get_poster_url(
                user=user,
                media_type=meta.get("type", "series"),
                kitsu_id=kitsu_id,
                mal_id=mal_id,
                anilist_id=anilist_id,
                imdb_id=imdb_id,
                fallback_poster=meta.get("poster"),
            )

        notice = build_expired_trackers_notice(user)
        if notice:
            curr_desc = meta.get("description", "")
            meta["description"] = f"{notice}\n\n\n{curr_desc}" if curr_desc else notice

        # Collect dynamic metadata headers
        dynamic_headers = []

        if user_status_hdr:
            dynamic_headers.append(user_status_hdr)

        if show_airing:
            airing_prov = effective_provs.get("airing", "anilist")
            al_data = al_data_override if (airing_prov == "anilist" and al_data_override) else None
            mal_data_airing = mal_data_override if (airing_prov == "mal" and mal_data_override) else None

            if airing_prov != "kitsu":
                next_airing_hdr = build_next_airing_header(al_data, mal_data=mal_data_airing)
                if next_airing_hdr:
                    dynamic_headers.append(next_airing_hdr)

        if show_filler and not episode_skips.filler:
            filler_arc_hdr = build_filler_arc_header(
                anizp_data, watched_progress=watched_progress, mal_id=mal_id, afl_types=afl_types,
            )
            if filler_arc_hdr:
                dynamic_headers.append(filler_arc_hdr)

        if dynamic_headers:
            header_text = "\n".join(dynamic_headers)
            curr_desc = meta.get("description", "")
            meta["description"] = f"{header_text}\n\n{curr_desc}" if curr_desc else header_text

        is_movie_page = media_type == "movie" or meta.get("type") == "movie"
        is_airing_series = (not is_movie_page) and (
            k_status in {"current", "releasing"} or (al_data_override or {}).get("status") == "RELEASING"
        )
        now_dt = datetime.now(UTC)
        next_airing = None
        last_aired = None
        if not is_movie_page:
            future_times = [as_utc(t) for t in release_times if as_utc(t) > now_dt]
            al_airing_at = ((al_data_override or {}).get("nextAiringEpisode") or {}).get("airingAt")
            if isinstance(al_airing_at, (int, float)) and al_airing_at > 0:
                al_dt = datetime.fromtimestamp(al_airing_at, UTC)
                if al_dt > now_dt:
                    future_times.append(al_dt)
            recent_cutoff = now_dt - timedelta(hours=2)
            recent_times = [as_utc(t) for t in release_times if recent_cutoff <= as_utc(t) <= now_dt]
            next_airing = min(future_times) if future_times else None
            last_aired = max(recent_times) if recent_times else None

        spoiler_applies = should_protect_spoilers(
            spoiler_mode,
            is_movie=is_movie_page,
            is_airing=is_airing_series or next_airing is not None,
        )
        if spoiler_applies:
            apply_spoiler_protection(meta, watched_progress)

        has_personalized = bool(
            episode_skips.any or notice or dynamic_headers or (show_watched and watched_progress > 0) or spoiler_applies
        )
        if has_personalized:
            cache_max_age, cache_stale = 60, 120
        else:
            if degraded or pending_episode_flags or stale_flags["anizp"]:
                cache_max_age, cache_stale = 300, 600
            elif schedule_eligible:
                cache_max_age, cache_stale = 3600, 600
            else:
                cache_max_age, cache_stale = 86400, 604800

            if not is_movie_page:
                orig_max_age = cache_max_age
                if is_airing_series:
                    cache_max_age = min(cache_max_age, 1800)
                if next_airing is not None:
                    seconds_until = int(round((next_airing - now_dt).total_seconds()))
                    cache_max_age = min(cache_max_age, max(60, seconds_until + 120))
                if last_aired is not None:
                    cache_max_age = min(cache_max_age, 300)
                airtime_lowered = cache_max_age < orig_max_age
                if stale_flags["kitsu"] and (is_airing_series or airtime_lowered):
                    cache_max_age = min(cache_max_age, 300)
                if cache_max_age < orig_max_age:
                    cache_stale = min(cache_stale, 600)
        from .stremio import unescape_meta_text

        unescape_meta_text(meta)
        return await respond_with({"meta": meta}, max_age=cache_max_age, stale_while_revalidate=cache_stale)
    except Exception:
        logger.exception("Could not build metadata")
        return await respond_with({"meta": {}})
    finally:
        _stale_fetches.reset(stale_token)


__all__ = [
    "meta_bp",
    "handle_root_meta",
    "handle_meta",
    "clean_imdb_id",
    "resolve_external_ids",
    "fetch_anizp_metadata",
    "fetch_cinemeta_metadata",
    "fetch_kitsu_meta",
    "fetch_provider_overrides",
    "apply_provider_overrides",
    "apply_metadata_provider_override",
    "build_user_status_header",
    "build_next_airing_header",
    "build_filler_arc_header",
    "build_expired_trackers_notice",
    "map_kitsu_to_stremio",
]

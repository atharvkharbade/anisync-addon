import datetime
import time
import urllib.parse

from quart import request

from app.api import anilist as anilist_api
from app.lib.catalog_defaults import new_episode_badge_enabled
from app.lib.id_resolver import bulk_resolve_to_kitsu
from app.lib.log import get_logger
from app.routes.catalog.formatting import (
    POSTER_PATH_SEGMENT,
    filter_adult_catalog_metas,
    format_catalog_metas_async,
    get_anilist_title,
)
from app.routes.catalog.sorting import (
    apply_catalog_dub_filter,
    prefilter_dubbed_entries,
    extract_item_metadata_fields,
    get_catalog_sorting,
    is_catalog_shuffle_enabled,
    resolve_title_lang,
    shuffle_catalog_items,
    sort_watchlist_items,
)
from app.routes.catalog.watchlist.common import (
    get_cached_anilist_custom_lists,
    get_cached_anilist_favourites,
    get_cached_anilist_user_anime_list,
    schedule_watchlist_kitsu_resolution,
)
from app.routes.utils import respond_with
from app.services.db import handle_invalid_anilist_token
from config import Config

logger = get_logger("catalog")


async def handle_anilist_catalog(user, user_id, catalog_type, catalog_id, filters, extras=""):
    is_favourites = catalog_id == "anilist_favourites"
    is_custom_list = catalog_id.startswith("anilist_custom_")
    extra = is_favourites or is_custom_list
    dub_prefiltered = False
    if not user.get("anilist_token") or not user.get("anilist_enabled", True) or user.get("anilist_token_expired"):
        return await respond_with({"metas": []})
    if extra and (
        user.get("is_guest") or not user.get("enable_catalogs", True)
        or (not request.args.get("preview") and catalog_id not in (user.get("catalogs") or []))
    ):
        return await respond_with({"metas": []})

    # Retrieve user's AniList numerical ID first
    anilist_uid = user.get("anilist_id")
    if anilist_uid:
        anilist_uid = int(anilist_uid)
    else:
        try:
            viewer = await anilist_api.get_viewer(user["anilist_token"])
            anilist_uid = int(viewer["id"])
            user["anilist_id"] = str(anilist_uid)
            from app.services.db import update_user_fields

            update_user_fields(user.get("uid") or user_id, {"anilist_id": str(anilist_uid)})
        except anilist_api.AnilistTokenInvalidError as e:
            logger.warning("AniList token invalid during viewer retrieval: %s", type(e).__name__)
            handle_invalid_anilist_token(user_id, expected_token=user["anilist_token"])
            return await respond_with({"metas": []})
        except Exception as e:
            logger.warning("Failed to retrieve AniList viewer ID: %s", type(e).__name__)
            return await respond_with({"metas": []})

    custom_list_name = ""

    if is_favourites:
        anilist_status = "FAVOURITES"
    elif is_custom_list:
        anilist_status = "CUSTOM"
    else:
        anilist_status = catalog_id.split("anilist_")[1].upper()
        if anilist_status == "WATCHING":
            anilist_status = "CURRENT"

    metas = []
    title_lang = user.get("title_language", "english")

    try:
        offset = max(0, int(filters.get("skip", 0)))
    except (ValueError, TypeError):
        offset = 0
    try:
        limit_val = request.args.get("limit") or filters.get("limit")
        page_limit = max(1, min(100, int(limit_val))) if limit_val else 40
    except (ValueError, TypeError):
        page_limit = 40

    try:
        # Map AniList status to watchlist category key for sorting settings
        if anilist_status in ["CURRENT", "REPEATING"]:
            category_key = "watching"
        elif anilist_status == "PLANNING":
            category_key = "planning"
        elif anilist_status == "COMPLETED":
            category_key = "completed"
        elif anilist_status == "PAUSED":
            category_key = "on_hold"
        elif anilist_status == "DROPPED":
            category_key = "dropped"
        else:
            category_key = "watching"

        custom_sort_enabled, sort_by, sort_order = get_catalog_sorting(user, catalog_id, category_key, url_filters=filters)

        if is_favourites:
            fav_nodes = await get_cached_anilist_favourites(user_id, user["anilist_token"], anilist_uid=anilist_uid)
            entries = [{"media": node} for node in fav_nodes if isinstance(node, dict) and node.get("id")]
        elif is_custom_list:
            target_key = catalog_id.removeprefix("anilist_custom_")
            custom_lists = await get_cached_anilist_custom_lists(user_id, user["anilist_token"], anilist_uid=anilist_uid)
            matched = next(
                (
                    lst for lst in custom_lists
                    if lst.get("name") and anilist_api.anilist_custom_list_key(lst["name"]) == target_key
                ),
                None,
            )
            if not matched:
                return await respond_with({"metas": []})
            custom_list_name = str(matched.get("name") or "")
            entries = list(matched.get("entries") or [])
        else:
            collection = await get_cached_anilist_user_anime_list(
                user_id, user["anilist_token"], anilist_uid=anilist_uid, status=anilist_status
            )
            lists = collection.get("lists", [])
            entries = []
            for user_list in lists:
                entries.extend(user_list.get("entries", []))

        # A user's own status lists keep every title (as in v1.5.3); only favourites and custom lists are filtered.
        if (is_favourites or is_custom_list) and user.get("hide_nsfw", True):
            entries = [
                e for e in entries
                if not (isinstance(e, dict) and isinstance(e.get("media"), dict) and e["media"].get("isAdult"))
            ]

        current_time = int(time.time())
        enable_new_ep_badge = new_episode_badge_enabled(user)
        sort_by_new_ep = user.get("sort_by_new_episodes", False)

        # Compute per-entry flags (with time-gating)
        def compute_al_flags(entry):
            media = (entry.get("media") or {}) if isinstance(entry, dict) else {}
            progress = entry.get("progress", 0) or 0
            total = media.get("episodes") or 0
            next_ep = media.get("nextAiringEpisode")
            next_ep_num = next_ep.get("episode") if next_ep else None
            next_ep_airing_at = next_ep.get("airingAt") if next_ep else None

            latest_aired_at = 0
            latest_aired_num = 0

            if next_ep_num and next_ep_airing_at:
                latest_aired_num = next_ep_num - 1
                latest_aired_at = next_ep_airing_at - 604800

            status = media.get("status", "")
            recently_finished = False
            if status == "FINISHED":
                end_date = media.get("endDate")
                if total > 0 and end_date:
                    y = end_date.get("year")
                    m = end_date.get("month") or 1
                    d = end_date.get("day") or 1
                    if y:
                        try:
                            dt = datetime.datetime(y, m, d, tzinfo=datetime.UTC)
                            end_ts = int(dt.timestamp())
                            if (current_time - end_ts) <= (604800 + 86400) and progress < total:
                                recently_finished = True
                                latest_aired_num = total
                                latest_aired_at = end_ts
                        except Exception:
                            pass

            # Detect newly released movie (release date in startDate / endDate)
            al_format = (media.get("format") or "").upper()
            is_movie = (al_format == "MOVIE") or (total == 1)

            if is_movie and not recently_finished and progress == 0:
                start_date = media.get("startDate") or media.get("endDate")
                if isinstance(start_date, dict):
                    y = start_date.get("year")
                    m = start_date.get("month") or 1
                    d = start_date.get("day") or 1
                    if y:
                        try:
                            dt = datetime.datetime(y, m, d, tzinfo=datetime.UTC)
                            rel_ts = int(dt.timestamp())
                            if 0 <= (current_time - rel_ts) <= (604800 + 86400):
                                recently_finished = True
                                latest_aired_num = 1
                                latest_aired_at = rel_ts
                        except Exception:
                            pass

            has_unwatched = False
            if latest_aired_num > 0:
                has_unwatched = progress < latest_aired_num
            elif total > 0:
                has_unwatched = progress < total
            else:
                has_unwatched = True

            is_airing = status in ["RELEASING", "NOT_YET_RELEASED"]

            is_new_ep = False
            if (
                (is_airing or recently_finished)
                and (enable_new_ep_badge or sort_by_new_ep)
                and latest_aired_num > 0
                and progress < latest_aired_num
            ):
                time_since_air = current_time - latest_aired_at
                if time_since_air <= 604800 or recently_finished:
                    is_new_ep = True

            return is_new_ep, has_unwatched, latest_aired_at, recently_finished

        # Dub filter before paging, so a page isn't emptied after slicing
        if not extra:
            entries, dub_prefiltered = await prefilter_dubbed_entries(
                entries, user, catalog_id,
                lambda entry: {
                    "id": f"anilist:{(entry.get('media') or {}).get('id')}",
                    "mal_id": (entry.get("media") or {}).get("idMal"),
                    "anilist_id": (entry.get("media") or {}).get("id"),
                } if isinstance(entry, dict) else {},
            )

        # Sorting & Shuffle
        if is_catalog_shuffle_enabled(user, catalog_id):
            entries = shuffle_catalog_items(
                entries, user_id, catalog_id, lambda entry: (entry.get("media") or {}).get("id"),
            )
        elif custom_sort_enabled and sort_by != "default":
            entries = sort_watchlist_items(entries, sort_by, sort_order, "anilist", bulk_details=None, title_lang=resolve_title_lang(user))
        elif sort_by_new_ep and anilist_status in ["CURRENT", "PLANNING"]:

            def get_al_priority(entry):
                is_new_ep, has_unwatched, latest_aired_at, recently_finished = compute_al_flags(entry)
                media = (entry.get("media") or {}) if isinstance(entry, dict) else {}
                status = media.get("status", "")
                is_airing = status in ["RELEASING", "NOT_YET_RELEASED"]
                updated_ts = entry.get("updatedAt") or 0 if isinstance(entry, dict) else 0

                next_ep = media.get("nextAiringEpisode")
                airing_at = next_ep.get("airingAt") if next_ep else None
                if not airing_at:
                    if recently_finished:
                        airing_at = latest_aired_at
                    else:
                        airing_at = 2**31 - 1

                if (is_airing or recently_finished) and is_new_ep:
                    group_idx = 0
                    secondary_sort = (-airing_at, -updated_ts)
                elif not is_airing and not recently_finished:
                    group_idx = 1
                    secondary_sort = (-updated_ts, 0)
                else:
                    group_idx = 2
                    secondary_sort = (airing_at, -updated_ts)

                return (group_idx, *secondary_sort)

            entries = sorted(entries, key=get_al_priority)
        elif not is_favourites:

            def get_al_updated_ts(entry):
                return (entry.get("updatedAt") or 0) if isinstance(entry, dict) else 0

            entries = sorted(entries, key=get_al_updated_ts, reverse=True)

        # Paginate the full sorted list
        paged_entries = entries if extra else entries[offset : offset + page_limit]

        # Resolve Kitsu IDs in bulk
        anilist_ids = [str(entry["media"]["id"]) for entry in paged_entries if isinstance(entry, dict) and entry.get("media") and isinstance(entry["media"], dict) and entry["media"].get("id")]
        kitsu_mappings = await bulk_resolve_to_kitsu(anilist_ids=anilist_ids, skip_external=True)

        # Collect unmapped items for background resolution (up to 10)
        unmapped_al = []
        for entry in paged_entries:
            if not isinstance(entry, dict) or not entry.get("media") or not isinstance(entry["media"], dict):
                continue
            al_id = str(entry["media"].get("id") or "")
            mal_id = str(entry["media"].get("idMal") or "") if entry["media"].get("idMal") else None
            if al_id and not kitsu_mappings.get(f"anilist:{al_id}"):
                unmapped_al.append(("anilist", al_id, mal_id))
        schedule_watchlist_kitsu_resolution(unmapped_al)

        # Build meta items
        for entry in paged_entries:
            try:
                media = (entry.get("media") or {}) if isinstance(entry, dict) else {}
                al_id = str(media.get("id") or "")
                if not al_id:
                    continue
                progress = entry.get("progress", 0) or 0

                is_new_ep = False
                if anilist_status in ["CURRENT", "PLANNING"]:
                    is_new_ep, _, _, _ = compute_al_flags(entry)

                name = get_anilist_title(media.get("title"), title_lang)

                cover_img = media.get("coverImage") or {}
                poster = (
                    cover_img.get("extraLarge")
                    or cover_img.get("large")
                    or cover_img.get("medium")
                    or ""
                )

                al_media_format = (media.get("format") or "tv").lower()
                is_movie = (al_media_format == "movie") or ((media.get("episodes") or 0) == 1)

                if is_new_ep and enable_new_ep_badge and poster:
                    encoded_url = urllib.parse.quote_plus(poster)
                    badge_style = user.get("badge_style", "modern")
                    badge_type = "movie" if is_movie else "episode"
                    poster = f"{Config.PROTOCOL}://{Config.REDIRECT_URL}/{POSTER_PATH_SEGMENT}/poster/{al_id}_a_22.jpg?url={encoded_url}&badge=new&badge_type={badge_type}&tracker=anilist&style={badge_style}&v=hd_poster_v3"

                kitsu_id = kitsu_mappings.get(f"anilist:{al_id}")
                stremio_id = f"kitsu:{kitsu_id}" if kitsu_id else f"anilist:{al_id}"

                stremio_type = "movie" if is_movie else "series"

                meta_fields = extract_item_metadata_fields(entry, "anilist", bulk_details=None)
                if is_favourites:
                    desc = "AniList Favourites."
                elif is_custom_list:
                    desc = f"AniList Custom List - {custom_list_name}.\nProgress: {progress} / {media.get('episodes') or '?'}."
                else:
                    desc = (
                        f"AniList Watchlist - {anilist_status.title()}.\n"
                        f"Progress: {progress} / {media.get('episodes') or '?'}."
                    )
                metas.append(
                    {
                        "id": stremio_id,
                        "type": stremio_type,
                        "name": name,
                        "poster": poster,
                        "background": media.get("bannerImage"),
                        "anilist_id": al_id,
                        "kitsu_id": kitsu_id,
                        "mal_id": str(media["idMal"]) if media.get("idMal") else None,
                        "isAdult": bool(media.get("isAdult")),
                        "genres": media.get("genres") or [],
                        "description": desc,
                        "score": meta_fields["score"],
                        "episodes": meta_fields["episodes"] or (media.get("episodes") or 0),
                        "year": meta_fields["year"],
                        "airing_at": meta_fields["airing_at"],
                        "updated_at": meta_fields["updated_at"],
                    }
                )
            except Exception as item_err:
                logger.debug("Skipping malformed AniList item in status %s: %s", anilist_status, type(item_err).__name__)
                continue
    except Exception as e:
        logger.warning("AniList catalog load failed for status %s: %s", anilist_status, type(e).__name__)

    if extra and user.get("hide_nsfw", True):
        metas = filter_adult_catalog_metas(metas)
    if not dub_prefiltered:
        metas = await apply_catalog_dub_filter(metas, user, catalog_id)
    if extra:
        metas = metas[offset : offset + page_limit]

    formatted_metas = await format_catalog_metas_async(metas, user, catalog_type, catalog_id)
    if extra:
        response = await respond_with({"metas": formatted_metas})
        response.headers["Cache-Control"] = "private, no-store"
        return response
    return await respond_with(
        {"metas": formatted_metas},
        max_age=300,
        stale_while_revalidate=600,
    )

import asyncio
from dataclasses import dataclass
from datetime import UTC, datetime
from functools import partial
from urllib.parse import unquote

from app.lib.id_resolver import resolve
from app.lib.log import get_logger
from app.services.anilist_service import sync_anilist_result as sync_anilist
from app.services.db.kitsu_grants import get_kitsu_grant
from app.services.kitsu_service import sync_kitsu_result as sync_kitsu
from app.services.mal_service import sync_mal_result as sync_mal
from app.services.simkl_service import rewatch_completed_enabled
from app.services.simkl_service import sync_simkl_result as sync_simkl
from app.services.sync_result import TrackerResult

TRACKER_TOKENS = {
    "mal": "mal_access_token", "anilist": "anilist_token", "simkl": "simkl_access_token", "kitsu": "kitsu_link_id",
}
_TRACKER_NAMES = {"mal": "MAL", "anilist": "AniList", "simkl": "Simkl", "kitsu": "Kitsu"}
_logger = get_logger("sync")


@dataclass(frozen=True)
class ParsedId:
    source: str
    id: str
    episode: int
    season: int | None = None


@dataclass(frozen=True)
class ResolvedIds:
    kitsu_id: str | None
    mal_id: str | None
    anilist_id: str | None
    simkl_id: str | None


DEFAULT_TRACKING_THRESHOLD = 75


def tracking_threshold(value) -> int:
    if type(value) not in (int, str):
        return DEFAULT_TRACKING_THRESHOLD
    try:
        return min(95, max(50, int(value)))
    except (TypeError, ValueError):
        return DEFAULT_TRACKING_THRESHOLD


def clean_content_id(content_id: str) -> str:
    # Stremio can append a video hash or filename after the ID.
    return unquote(content_id).partition("/")[0]


def parse_stremio_id(content_id: str, *, strict: bool = False) -> ParsedId | None:
    clean_id = content_id.partition("/")[0] if strict else clean_content_id(content_id)
    source, _, remainder = clean_id.partition(":")
    if source not in ("kitsu", "mal", "anilist", "simkl"):
        return None

    raw_id, *parts = remainder.split(":")
    media_id = raw_id.strip()
    if not (0 < len(media_id) <= 12 and media_id.isdecimal()):
        return None

    if strict and (
        not raw_id.isascii() or raw_id != media_id or int(media_id) < 1 or len(parts) > 2
        or any(not (0 < len(part) <= 6 and part.isascii() and part.isdecimal()) for part in parts)
        or (parts and int(parts[-1]) < 1)
    ):
        return None

    episode = 1
    season = None
    if parts:
        raw_episode = parts[1] if len(parts) == 2 else parts[0]
        if len(raw_episode) <= 6 and raw_episode.isdecimal():
            episode = int(raw_episode)
    if len(parts) == 2 and len(parts[0]) <= 6 and parts[0].isdecimal():
        season = int(parts[0])
    return ParsedId(source, media_id, episode, season)


def _kitsu_sync_enabled(user: dict, grant: dict | None) -> bool:
    return bool(
        grant and not grant.get("token_expired")
        and user.get("kitsu_enabled", True) and user.get("kitsu_sync_progress", True)
    )


def progress_sync_enabled(user: dict, tracker: str) -> bool:
    if tracker == "kitsu":
        return _kitsu_sync_enabled(user, get_kitsu_grant(user, {"token_expired": 1}))
    return bool(
        user.get(TRACKER_TOKENS[tracker])
        and user.get(f"{tracker}_enabled", True)
        and user.get(f"{tracker}_sync_progress", True)
    )


async def _simkl_id_by_kitsu(kitsu_id: str) -> str | None:
    """Simkl's match for a show only Kitsu's ID is known for. Its list can name another show, so Fribb has the last word."""
    from app.api.simkl import find_id_by_kitsu
    from app.services.db.ids import is_fallback_miss, is_listed_elsewhere, record_fallback_miss

    if is_fallback_miss("kitsu_simkl", kitsu_id):
        return None
    try:
        simkl_id = await find_id_by_kitsu(kitsu_id)
        if not simkl_id or is_listed_elsewhere("simkl_id", simkl_id, kitsu_id):
            record_fallback_miss("kitsu_simkl", kitsu_id, "no match of its own")
            return None
    except Exception as error:
        _logger.warning("Simkl lookup failed for kitsu_id=%s: %s", kitsu_id, type(error).__name__)
        return None
    return simkl_id  # Not saved: Fribb may list it under another show later.


async def resolve_ids(parsed: ParsedId) -> ResolvedIds:
    kitsu_id = parsed.id if parsed.source == "kitsu" else None
    mal_id = parsed.id if parsed.source == "mal" else None
    anilist_id = parsed.id if parsed.source == "anilist" else None
    simkl_id = parsed.id if parsed.source == "simkl" else None

    if not kitsu_id:
        if mal_id:
            from app.lib.id_resolver import resolve_mal_to_kitsu

            kitsu_id = await resolve_mal_to_kitsu(mal_id)
        elif anilist_id:
            from app.lib.id_resolver import resolve_anilist_to_kitsu

            kitsu_id = await resolve_anilist_to_kitsu(anilist_id)
        elif simkl_id:
            from app.lib.id_resolver import resolve_simkl_to_kitsu

            kitsu_id = await resolve_simkl_to_kitsu(simkl_id)

    if kitsu_id and parsed.source != "kitsu":
        from app.services.db import get_cached_ids_by_anilist, get_cached_ids_by_mal, get_cached_ids_by_simkl

        find = {
            "mal": get_cached_ids_by_mal, "anilist": get_cached_ids_by_anilist, "simkl": get_cached_ids_by_simkl
        }[parsed.source]
        row = find(parsed.id)
        if isinstance(row, dict) and row.get("is_other_part"):
            # The trackers split this show: its main IDs belong to another part.
            return ResolvedIds(kitsu_id, row.get("mal_id"), row.get("anilist_id"), row.get("simkl_id"))

    if kitsu_id:
        resolved_mal, resolved_al = await resolve(kitsu_id)
        mal_id = mal_id or resolved_mal
        anilist_id = anilist_id or resolved_al
        _logger.debug("Resolved: kitsu=%s → mal=%s anilist=%s", kitsu_id, mal_id, anilist_id)

    from app.services.db import cache_ids, db, get_cached_ids

    cached_ids = get_cached_ids(kitsu_id) if kitsu_id else None
    if cached_ids:
        # Keep a Simkl ID that came with the request (simkl:<id>); only fill it from the cache when missing
        simkl_id = simkl_id or cached_ids.get("simkl_id")
    if not simkl_id and kitsu_id:
        try:
            fribb_doc = db.fribb_mappings.find_one({"kitsu_id": int(kitsu_id)})
            if fribb_doc and fribb_doc.get("simkl_id"):
                simkl_id = str(fribb_doc["simkl_id"])
                try:
                    cache_ids(kitsu_id, fribb_doc.get("mal_id"), fribb_doc.get("anilist_id"), simkl_id=simkl_id)
                except Exception:
                    pass
        except Exception:
            pass

    if kitsu_id and not (mal_id or anilist_id or simkl_id):
        simkl_id = await _simkl_id_by_kitsu(kitsu_id)

    return ResolvedIds(kitsu_id, mal_id, anilist_id, simkl_id)


async def sync_episode(
    user: dict,
    ids: ResolvedIds,
    episode: int,
    *,
    content_type: str,
    source: str = "subtitles",
    season: int | None = None,
    cache_user_id: str | None = None,
    trackers: set[str] | None = None,
    allow_rewatch: bool = True,
    simkl_result: TrackerResult | None = None,
    simkl_episodes: list[tuple[int, int]] | None = None,
    before_write=None,
    on_result=None,
    bookkeep: bool = True,
    watched_numbering: bool = False,
) -> dict[str, TrackerResult]:
    selected = TRACKER_TOKENS.keys() if trackers is None else trackers

    kitsu_id, mal_id, anilist_id, simkl_id = ids.kitsu_id, ids.mal_id, ids.anilist_id, ids.simkl_id
    mal_sync = progress_sync_enabled(user, "mal")
    anilist_sync = progress_sync_enabled(user, "anilist")
    simkl_sync = progress_sync_enabled(user, "simkl")
    kitsu_grant = get_kitsu_grant(user, {"token_expired": 1}) if "kitsu" in selected else None
    kitsu_sync = _kitsu_sync_enabled(user, kitsu_grant)

    tasks = {}
    sync_unlisted = user.get("sync_unlisted", True)
    user_rewatch = rewatch_completed_enabled(user)
    allow_rewatch = allow_rewatch and user_rewatch
    count_options = {"allow_rewatch": allow_rewatch} if not allow_rewatch else {}
    for tracker, enabled, media_id, sync in (
        ("mal", mal_sync, mal_id, sync_mal),
        ("anilist", anilist_sync, anilist_id, sync_anilist),
        ("kitsu", kitsu_sync, kitsu_id, sync_kitsu),
    ):
        if tracker in selected and enabled and media_id:
            options = dict(count_options)
            if before_write:
                options["before_write"] = partial(before_write, tracker)
            tasks[tracker] = partial(sync, user, media_id, episode, sync_unlisted, **options)
    if "simkl" in selected and simkl_result is None and simkl_sync and any((mal_id, anilist_id, simkl_id)):
        # Never by Kitsu ID alone: Simkl would match it by its own list, which can name another show.
        simkl_season = season if season is not None else 1
        simkl_episode = episode
        anizp_total_episodes = None
        if simkl_episodes is None and (anilist_id or mal_id) and (not before_write or content_type != "movie"):
            try:
                from app.routes.meta import fetch_anizp_metadata

                anizp_data = await fetch_anizp_metadata(anilist_id=anilist_id, mal_id=mal_id)
                if anizp_data and isinstance(anizp_data, dict):
                    anizp_total_episodes = anizp_data.get("episodeCount")
                # No season/episode remap: Simkl numbers each anime entry from episode 1 of its
                # own season 1 (JJK Season 2 ep 23 is season 1 ep 23 there; "season 2" matches nothing).
            except Exception as e:
                _logger.debug("Could not read the episode count from AniZip for Simkl: %s", type(e).__name__)

        simkl_options = {}
        if before_write:
            simkl_options["before_write"] = partial(before_write, "simkl")
        if simkl_episodes is not None:
            simkl_options["episodes"] = simkl_episodes
        if not user_rewatch:
            # Only the user's choice applies here; the event-retry rewatch guard is for the other trackers.
            simkl_options["allow_rewatch"] = False
        tasks["simkl"] = partial(
            sync_simkl, user,
            kitsu_id,
            mal_id,
            anilist_id,
            simkl_episode,
            content_type,
            sync_unlisted,
            simkl_id=simkl_id,
            season=simkl_season,
            total_episodes=anizp_total_episodes,
            **simkl_options,
        )

    results = {"simkl": simkl_result} if "simkl" in selected and simkl_result is not None else {}
    for tracker, token_field in TRACKER_TOKENS.items():
        if tracker not in selected or tracker in tasks or tracker in results:
            continue
        if tracker == "kitsu":
            if kitsu_grant is None:
                reason = "not connected"
            elif kitsu_grant.get("token_expired"):
                reason = "token expired"
            elif not kitsu_sync:
                reason = "sync off"
            else:
                reason = "no ID mapping"
        elif not user.get(token_field):
            reason = "not connected"
        elif not user.get(f"{tracker}_enabled", True) and user.get(f"{tracker}_token_expired"):
            reason = "token expired"
        elif not progress_sync_enabled(user, tracker):
            reason = "sync off"
        else:
            reason = "no ID mapping"
        results[tracker] = TrackerResult("skipped", reason)

    if on_result:
        for tracker, result in results.items():
            on_result(tracker, result)

    async def run(tracker, sync):
        try:
            outcome = await sync()
            result = outcome if isinstance(outcome, TrackerResult) else TrackerResult.from_status(outcome)
        except Exception as error:
            if before_write:
                _logger.warning("%s sync task failed: %s", _TRACKER_NAMES[tracker], type(error).__name__)
            else:
                _logger.error("%s sync task failed", _TRACKER_NAMES[tracker], exc_info=error)
            result = TrackerResult("fail", f"error {type(error).__name__}")
        if on_result:
            on_result(tracker, result)
        results[tracker] = result

    outcomes = await asyncio.gather(*(run(tracker, sync) for tracker, sync in tasks.items()), return_exceptions=True)
    for outcome in outcomes:
        if isinstance(outcome, BaseException):
            raise outcome
    if bookkeep:
        record_sync_results(
            user, ids, episode, results, source=source, cache_user_id=cache_user_id, update_cache=True,
            event_job=trackers is not None, watched_kind=content_type if watched_numbering else None,
        )
    return results


def _cached_title(ids, user) -> str | None:
    """Show title from our caches, in the user's title language."""
    try:
        from app.routes.catalog.formatting import get_anilist_title, get_kitsu_title
        from app.services.db import db

        lang = user.get("title_language")
        found = []
        if ids.anilist_id and str(ids.anilist_id).isdigit():
            al_id = int(ids.anilist_id)
            doc = db.get_collection("anilist_airing_cache").find_one({"anilist_id": al_id}, {"title": 1})
            found.append(("al", (doc or {}).get("title")))
            doc = db.get_collection("anilist_meta_cache").find_one({"anilist_id": al_id}, {"data.title": 1})
            found.append(("al", ((doc or {}).get("data") or {}).get("title")))
        if ids.kitsu_id:
            kid = str(ids.kitsu_id)
            query = {"kitsu_id": {"$in": [kid, int(kid)]}} if kid.isdigit() else {"kitsu_id": kid}
            doc = db.get_collection("kitsu_meta_cache").find_one(query, {"data.attributes": 1, "data.data.attributes": 1})
            data = (doc or {}).get("data") or {}
            found.append(("kitsu", data.get("attributes") or (data.get("data") or {}).get("attributes")))
        for source, value in found:
            if not isinstance(value, dict) or not value:
                continue
            title = get_anilist_title(value, lang) if source == "al" else get_kitsu_title(value, lang)
            if title and title.strip() and title != "Unknown":
                return title.strip()
    except Exception as error:
        _logger.debug("Cached title lookup failed: %s", type(error).__name__)
    return None


def record_sync_results(
    user, ids, episode, results, *, source, cache_user_id=None, update_cache=False, event_job=True, watched_kind=None,
):
    from app.services.db import update_user_fields, update_user_watchlist_cache_progress, users_collection

    kitsu_id, mal_id, anilist_id, simkl_id = ids.kitsu_id, ids.mal_id, ids.anilist_id, ids.simkl_id
    updated_trackers = {tracker for tracker, result in results.items() if result.status == "ok"}
    if update_cache and updated_trackers:
        update_user_watchlist_cache_progress(
            user_id=cache_user_id or user["uid"],
            episode=episode,
            mal_id=mal_id,
            anilist_id=anilist_id,
            simkl_id=simkl_id,
            trackers=updated_trackers,
            **({"kitsu_id": kitsu_id, "kitsu_link_id": user["kitsu_link_id"]} if "kitsu" in updated_trackers and user.get("kitsu_link_id") else {}),
        )

    completed_at = datetime.now(UTC)
    # AniSync's own title in the user's title language, so every tracker card names the show the
    # same way the catalogs do; a tracker's own name only when AniSync has none cached.
    title = _cached_title(ids, user) or next(
        (result.title for result in results.values() if isinstance(result.title, str) and result.title.strip()),
        None,
    )
    set_fields = {}
    kitsu_fields = {}
    notes = []
    synced = []
    for tracker, name in _TRACKER_NAMES.items():
        if tracker not in results:
            continue
        result = results[tracker]
        if result.status == "ok":
            synced.append(name)
        else:
            notes.append(f"{name} {result.status}: {result.reason}")
        sync_enabled = event_job or progress_sync_enabled(user, tracker)
        if sync_enabled:
            prefix = f"last_sync.{tracker}"
            tracker_fields = kitsu_fields if tracker == "kitsu" else set_fields
            tracker_fields.update(
                {
                    f"{prefix}.at": completed_at,
                    f"{prefix}.status": result.status,
                    f"{prefix}.source": source,
                    f"{prefix}.reason": result.reason,
                    f"{prefix}.title": title,
                    f"{prefix}.episode": episode,
                }
            )
            if result.status == "ok":
                tracker_fields.update(
                    {
                        f"{prefix}.last_ok_at": completed_at,
                        f"{prefix}.last_ok_title": title,
                        f"{prefix}.last_ok_episode": episode,
                    }
                )
    if set_fields:
        update_user_fields(str(user["uid"]), set_fields)
    if kitsu_fields:
        try:
            users_collection.update_one(
                {"uid": str(user["uid"]), "kitsu_link_id": user.get("kitsu_link_id")}, {"$set": kitsu_fields},
            )
        except Exception as error:
            _logger.warning("Could not save Kitsu sync result: %s", type(error).__name__)

    if watched_kind and updated_trackers and kitsu_id and not user.get("is_guest"):
        try:
            from app.services.watched_push import request_episode_sync

            request_episode_sync(
                str(user["uid"]), ids, episode, kind=watched_kind, title=title,
                contiguous=bool(updated_trackers & {"mal", "anilist", "kitsu"}),
            )
        except Exception as error:
            _logger.warning("Could not schedule watched sync: %s", type(error).__name__)

    if event_job and not synced:
        return

    fallback = next(
        (
            f"{tracker}:{identifier}"
            for tracker, identifier in (
                ("kitsu", kitsu_id),
                ("mal", mal_id),
                ("anilist", anilist_id),
                ("simkl", simkl_id),
            )
            if identifier
        ),
        "unknown item",
    )
    # Upstream titles may contain line breaks.
    label = '"' + " ".join(title.split()) + '"' if title else fallback
    _logger.info(
        "Synced %s ep %d → %s%s",
        label,
        episode,
        ", ".join(synced) or "no updates",
        f" ({'; '.join(notes)})" if notes else "",
        extra={"sync_source": source},
    )

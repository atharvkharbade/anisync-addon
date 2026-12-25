import asyncio
import time
from collections import defaultdict
from collections.abc import Callable

import httpx

from app.lib.log import get_logger
from app.services import db as db_service

# In-memory per-user rate limiting for on-demand tracker queries
logger = get_logger("meta")


_meta_fallback_rate_limits: dict[str, list[float]] = defaultdict(list)
_FALLBACK_RATE_LIMIT = 10  # Max 10 on-demand tracker queries per 60 seconds per user

# AniList limits each token to ~30 requests a minute; 5 per worker keeps 4 workers near 20.
_anilist_lookup_times: dict[str, list[float]] = defaultdict(list)
_ANILIST_RATE_LIMIT = 5
# This worker's copy of the 429 pause, so requests that loaded the user before it was stored see it too.
_anilist_paused_until: dict[str, float] = {}


def _hit_limit(store: dict[str, list[float]], user_key: str, limit: int) -> bool:
    now = time.time()
    ts_list = [t for t in store[user_key] if now - t < 60]
    if len(ts_list) >= limit:
        store[user_key] = ts_list
        return True
    ts_list.append(now)
    store[user_key] = ts_list
    return False


def _is_rate_limited(user_key: str) -> bool:
    return _hit_limit(_meta_fallback_rate_limits, user_key, _FALLBACK_RATE_LIMIT)


def _anilist_paused(user: dict, user_key: str) -> bool:
    from app.services.db import is_anilist_rate_limited

    return _anilist_paused_until.get(user_key, 0) > time.time() or is_anilist_rate_limited(user)


def _format_status_header(status_info: dict) -> str | None:
    status = (status_info.get("status") or "").strip().lower()
    progress = status_info.get("progress") or 0
    total_eps = status_info.get("total_episodes") or 0
    score = status_info.get("score") or 0
    if score > 10:
        score = round(score / 10.0, 1)

    status_display_map = {
        "watching": "Watching",
        "current": "Watching",
        "planned": "Plan to Watch",
        "completed": "Completed",
        "repeating": "Repeating",
        "planning": "Plan to Watch",
        "plan_to_watch": "Plan to Watch",
        "plantowatch": "Plan to Watch",
        "on_hold": "On Hold",
        "paused": "On Hold",
        "hold": "On Hold",
        "dropped": "Dropped",
    }
    status_title = status_display_map.get(status, status.capitalize() if status else "Tracked")

    parts = [f"Status: {status_title}"]
    if status in ["watching", "current", "repeating", "on_hold", "paused", "hold", "dropped", "completed"] and progress > 0:
        if total_eps > 0:
            parts.append(f"Progress: {progress}/{total_eps} Ep")
        else:
            parts.append(f"Progress: {progress} Ep")

    if score > 0:
        score_str = int(score) if float(score).is_integer() else f"{score:.1f}"
        parts.append(f"Your Rating: {score_str}/10")

    return f"[{' • '.join(parts)}]"


_MAL_HEAD_START_SECONDS = 0.4


def _normalize_total_episodes(value) -> int | None:
    try:
        num = int(value)
    except (TypeError, ValueError):
        return None
    return num if num > 0 else None


async def _fetch_kitsu_entry(user: dict, kitsu_id: str) -> tuple[dict | None, bool]:
    if not user.get("kitsu_link_id") or not user.get("kitsu_enabled", True):
        return None, False
    from app.api.kitsu import get_library_entry
    from app.services.kitsu_user_auth import call_with_kitsu_token

    try:
        async with asyncio.timeout(2.5):
            entry = await call_with_kitsu_token(
                str(user["uid"]), lambda token: get_library_entry(token, str(user["kitsu_user_id"]), kitsu_id),
                link_id=user["kitsu_link_id"], count_strikes=False,
            )
        if entry and entry.get("status"):
            return entry, False
        return None, False
    except Exception as error:
        logger.debug("On-demand Kitsu status lookup skipped: %s", type(error).__name__)
        return None, True


async def lookup_kitsu_status(
    user: dict, kitsu_id: str, *, use_rate_limit: bool = True, on_failure: Callable[[], None] | None = None,
) -> dict | None:
    """Look up Kitsu progress live. `on_failure` runs when the answer is unknown (error or rate limit),
    as opposed to the title simply not being on the user's list."""
    if not user.get("kitsu_link_id") or not user.get("kitsu_enabled", True):
        return None
    if use_rate_limit and _is_rate_limited(str(user["uid"])):
        if on_failure:
            on_failure()
        return None
    from app.services.db.watchlist import kitsu_entry_status, save_kitsu_anime_status

    entry, failed = await _fetch_kitsu_entry(user, kitsu_id)
    if failed and on_failure:
        on_failure()
    if entry and save_kitsu_anime_status(user, kitsu_id, entry):
        status_info = kitsu_entry_status(entry)
        total_eps = _normalize_total_episodes(status_info.get("total_episodes"))
        status_info["total_episodes"] = total_eps
        if total_eps:
            status_info["progress"] = min(int(status_info.get("progress") or 0), total_eps)
        return status_info
    return None


async def resolve_user_status(
    user: dict | None,
    user_id: str,
    mal_id: str | None = None,
    anilist_id: str | None = None,
    simkl_id: str | None = None,
    kitsu_id: str | None = None,
) -> tuple[str | None, dict | None, bool]:
    # 1. Check local caches (user_anime_status_cache + user_watchlist_cache)
    status_info = db_service.get_user_anime_meta_status(
        user_id, mal_id=mal_id, anilist_id=anilist_id, simkl_id=simkl_id,
        **({"kitsu_id": kitsu_id} if kitsu_id else {}),
    )
    if status_info:
        normalized = {**status_info, "total_episodes": _normalize_total_episodes(status_info.get("total_episodes"))}
        return _format_status_header(normalized), normalized, False

    # 2. If not in cache, perform on-demand tracker lookups in MAL > AniList > Kitsu priority
    if not user and user_id:
        from app.services.db.users import get_user
        user = get_user(user_id)

    if not user:
        return None, None, False

    canonical_uid = str(user.get("uid") or user_id)

    mal_eligible = bool(mal_id and user.get("mal_enabled", True) and user.get("mal_access_token"))
    al_eligible = False
    # AniList skipped only for a 429 pause: the status is unknown, not "not on the list".
    al_paused = False
    if anilist_id and user.get("anilist_enabled", True) and user.get("anilist_token") and user.get("anilist_id"):
        from app.services.db import is_anilist_in_cooldown

        if not is_anilist_in_cooldown(user):
            al_paused = _anilist_paused(user, canonical_uid)
            al_eligible = not al_paused
    kitsu_eligible = bool(kitsu_id and user.get("kitsu_link_id") and user.get("kitsu_enabled", True))

    ordered_names = [
        name
        for name, eligible in (("mal", mal_eligible), ("anilist", al_eligible), ("kitsu", kitsu_eligible))
        if eligible
    ]
    if not ordered_names:
        return None, None, al_paused

    if _is_rate_limited(canonical_uid):
        # Unknown, not "not on the list": report it so the response isn't cached for a day.
        return None, None, True

    async def _lookup_mal() -> tuple[dict | None, bool]:
        try:
            from app.api import mal as mal_api
            from app.api.mal import MalTokenInvalidError
            from app.services.db import get_or_refresh_mal_token, handle_invalid_mal_token, reset_mal_error_counter

            mal_token = await get_or_refresh_mal_token(canonical_uid)
            if not mal_token:
                return None, False
            mal_details = await asyncio.wait_for(mal_api.get_anime_details(mal_token, str(mal_id)), timeout=2.5)
            reset_mal_error_counter(canonical_uid, expected_token=mal_token)
            my_status = mal_details.get("my_list_status")
            if my_status and my_status.get("status"):
                return {
                    "tracker": "mal",
                    "status": my_status.get("status"),
                    "progress": my_status.get("num_episodes_watched") or 0,
                    "total_episodes": mal_details.get("num_episodes") or 0,
                    "score": my_status.get("score") or 0,
                }, False
            return None, False
        except MalTokenInvalidError as e:
            logger.warning("MAL token invalid during on-demand lookup: %s", type(e).__name__)
            handle_invalid_mal_token(canonical_uid, expected_token=mal_token)
            return None, True
        except Exception as e:
            logger.debug("On-demand MAL status lookup skipped for anime %s: %s", mal_id, type(e).__name__)
            return None, True

    async def _lookup_anilist() -> tuple[dict | None, bool]:
        try:
            from app.api import anilist as anilist_api
            from app.api.anilist import AnilistTokenInvalidError
            from app.services.db import handle_invalid_anilist_token, reset_anilist_error_counter

            al_uid = user.get("anilist_id")
            if not al_uid:
                return None, False
            # Check again: another request may have hit a 429 while MAL had its head start.
            if _anilist_paused(user, canonical_uid):
                return None, True
            if _hit_limit(_anilist_lookup_times, canonical_uid, _ANILIST_RATE_LIMIT):
                return None, True
            query = """
            query ($userId: Int, $mediaId: Int) {
              MediaList(userId: $userId, mediaId: $mediaId) {
                status
                progress
                score
                media {
                  episodes
                }
              }
            }
            """
            data = await asyncio.wait_for(
                anilist_api._gql(
                    user["anilist_token"], query, {"userId": int(al_uid), "mediaId": int(anilist_id)}, retry_429=False,
                ),
                timeout=2.5,
            )
            reset_anilist_error_counter(canonical_uid, expected_token=user["anilist_token"])
            entry = (data.get("data") or {}).get("MediaList")
            if entry and entry.get("status"):
                raw_sc = entry.get("score") or 0
                sc = round(raw_sc / 10.0, 1) if raw_sc > 10 else raw_sc
                return {
                    "tracker": "anilist",
                    "status": entry.get("status"),
                    "progress": entry.get("progress") or 0,
                    "total_episodes": (entry.get("media") or {}).get("episodes") or 0,
                    "score": sc,
                }, False
            return None, False
        except AnilistTokenInvalidError as e:
            logger.warning("AniList token invalid during on-demand lookup: %s", type(e).__name__)
            handle_invalid_anilist_token(canonical_uid, expected_token=user["anilist_token"])
            return None, True
        except httpx.HTTPStatusError as e:
            code = e.response.status_code
            if code == 404:
                # AniList answers 404 when the show isn't on the user's list.
                return None, False
            if code == 429:
                from app.services.db import set_anilist_rate_limited
                from app.services.db.tokens import anilist_rate_limit_seconds

                seconds = anilist_rate_limit_seconds(e.response.headers.get("Retry-After"))
                _anilist_paused_until[canonical_uid] = set_anilist_rate_limited(canonical_uid, seconds)
                logger.info("AniList rate limited this user; pausing status lookups for %ss", seconds)
            else:
                logger.debug("On-demand AniList status lookup skipped for anime %s: HTTP %s", anilist_id, code)
            return None, True
        except Exception as e:
            logger.debug("On-demand AniList status lookup skipped for anime %s: %s", anilist_id, type(e).__name__)
            return None, True

    async def _lookup_kitsu() -> tuple[dict | None, bool]:
        entry, failed = await _fetch_kitsu_entry(user, kitsu_id)
        if not entry:
            return None, failed
        from app.services.db.watchlist import kitsu_entry_status

        return {**kitsu_entry_status(entry), "_raw_entry": entry}, False

    lookup_fns = {"mal": _lookup_mal, "anilist": _lookup_anilist, "kitsu": _lookup_kitsu}
    tasks: dict[str, asyncio.Task] = {}
    task_to_name: dict[asyncio.Task, str] = {}
    results: dict[str, tuple[dict | None, bool]] = {}

    def _start(name: str) -> asyncio.Task:
        t = asyncio.create_task(lookup_fns[name]())
        tasks[name] = t
        task_to_name[t] = name
        return t

    def _consume(task: asyncio.Task) -> None:
        name = task_to_name[task]
        if task.cancelled():
            results[name] = (None, False)
            return
        exc = task.exception()
        if exc is not None:
            logger.debug("On-demand %s status lookup failed: %s", name, type(exc).__name__)
            results[name] = (None, True)
            return
        results[name] = task.result()

    def _decided() -> tuple[bool, dict | None]:
        for name in ordered_names:
            if name not in results:
                return False, None
            cand, _ = results[name]
            if cand is not None:
                return True, cand
        return True, None

    chosen: dict | None = None
    try:
        decided = False
        pending: set[asyncio.Task] = set()
        if mal_eligible:
            mal_task = _start("mal")
            done, pending = await asyncio.wait({mal_task}, timeout=_MAL_HEAD_START_SECONDS)
            for t in done:
                _consume(t)
            decided, chosen = _decided()

        if not decided:
            for name in ("anilist", "kitsu"):
                if name in ordered_names and name not in tasks:
                    pending.add(_start(name))

            while pending and not decided:
                done, pending = await asyncio.wait(pending, return_when=asyncio.FIRST_COMPLETED)
                for t in done:
                    _consume(t)
                decided, chosen = _decided()
    finally:
        to_cancel = [t for t in tasks.values() if not t.done()]
        for t in to_cancel:
            t.cancel()
        if to_cancel:
            await asyncio.gather(*to_cancel, return_exceptions=True)

    any_failed = any(err for _, err in results.values())
    if not chosen:
        return None, None, any_failed or al_paused

    if chosen["tracker"] == "kitsu":
        from app.services.db.watchlist import save_kitsu_anime_status

        if not save_kitsu_anime_status(user, kitsu_id, chosen["_raw_entry"]):
            return None, None, any_failed or al_paused
    else:
        db_service.save_user_anime_meta_status(
            canonical_uid,
            status=chosen["status"],
            progress=chosen["progress"],
            total_episodes=chosen["total_episodes"],
            score=chosen["score"],
            mal_id=mal_id,
            anilist_id=anilist_id,
            simkl_id=simkl_id,
            tracker=chosen["tracker"],
        )

    total_eps = _normalize_total_episodes(chosen.get("total_episodes"))
    prog = int(chosen.get("progress") or 0)
    if total_eps and total_eps > 0:
        prog = min(prog, total_eps)
    chosen_status = {
        "status": chosen["status"],
        "progress": prog,
        "total_episodes": total_eps,
        "score": chosen.get("score") or 0,
        "tracker": chosen["tracker"],
    }
    return _format_status_header(chosen_status), chosen_status, any_failed


async def build_user_status_header(
    user: dict | None,
    user_id: str,
    mal_id: str | None = None,
    anilist_id: str | None = None,
    simkl_id: str | None = None,
    kitsu_id: str | None = None,
) -> str | None:
    header, _, _ = await resolve_user_status(
        user, user_id, mal_id=mal_id, anilist_id=anilist_id, simkl_id=simkl_id, kitsu_id=kitsu_id,
    )
    return header


def build_next_airing_header(anilist_data: dict | None = None, mal_data: dict | None = None) -> str | None:
    if anilist_data:
        al_status = anilist_data.get("status")
        # Only check nextAiringEpisode if show is actively releasing or unreleased
        if al_status in ["RELEASING", "NOT_YET_RELEASED"] or not al_status:
            next_ep = anilist_data.get("nextAiringEpisode")
            if next_ep:
                ep_num = next_ep.get("episode")
                time_until = next_ep.get("timeUntilAiring")
                if time_until is not None and ep_num is not None and time_until > 0:
                    if time_until < 3600:
                        mins = max(1, time_until // 60)
                        time_str = f"in {mins}m"
                    elif time_until < 86400:
                        hours = max(1, time_until // 3600)
                        time_str = f"in {hours}h"
                    else:
                        days = max(1, time_until // 86400)
                        time_str = f"in {days}d"
                    return f"[Next Airing: Episode {ep_num} releases {time_str}]"

    if mal_data:
        mal_status = (mal_data.get("status") or "").lower().replace(" ", "_")
        # Strictly ignore historical broadcast slots for finished anime
        if mal_status in ["currently_airing", "not_yet_aired"]:
            broadcast = mal_data.get("broadcast") or {}
            day = broadcast.get("day") or broadcast.get("day_of_the_week")
            time_str = broadcast.get("time") or broadcast.get("start_time")
            if day and time_str:
                return f"[Next Airing: Broadcasts {day} at {time_str} JST]"

    return None


def build_filler_arc_header(
    anizp_data: dict | None,
    watched_progress: int = 0,
    mal_id: str | None = None,
    *,
    afl_types: dict[int, str] | None = None,
) -> str | None:
    if afl_types is not None:
        filler_eps_set = {number for number, kind in afl_types.items() if kind == "filler"}
    else:
        filler_eps_set = set()
        if mal_id:
            try:
                from app.services.db import jikan_cache_collection

                docs = jikan_cache_collection.find({"mal_id": str(mal_id), "filler": True}, {"episode": 1})
                for doc in docs:
                    ep = doc.get("episode")
                    if isinstance(ep, int):
                        filler_eps_set.add(ep)
            except Exception as e:
                logger.debug("Could not query jikan_cache for filler arc header: %s", type(e).__name__)

        if anizp_data:
            episodes = anizp_data.get("episodes") or {}
            for ep_key, ep_info in episodes.items():
                if isinstance(ep_info, dict) and (ep_info.get("isFiller") is True or ep_info.get("filler") is True):
                    try:
                        filler_eps_set.add(int(ep_key))
                    except ValueError:
                        pass

    if not filler_eps_set:
        return None

    filler_eps = sorted(filler_eps_set)

    ranges = []
    start = filler_eps[0]
    end = filler_eps[0]

    for ep in filler_eps[1:]:
        if ep == end + 1:
            end = ep
        else:
            ranges.append((start, end))
            start = ep
            end = ep
    ranges.append((start, end))

    range_strs = []
    for r_start, r_end in ranges:
        if r_start == r_end:
            range_strs.append(f"Ep {r_start}")
        else:
            range_strs.append(f"Episodes {r_start}–{r_end}")

    if not range_strs:
        return None

    target_ep = (watched_progress + 1) if (watched_progress is not None and watched_progress >= 0) else 1

    for r_start, r_end in ranges:
        if r_start <= target_ep <= r_end and (watched_progress > 0 or target_ep == 1):
            if r_start == r_end:
                return f"[Current Filler Episode: Ep {r_start}]"
            return f"[Current Filler Arc: Episodes {r_start}–{r_end}]"

    if watched_progress == 0:
        if len(range_strs) <= 3:
            if len(filler_eps) == 1:
                return f"[Filler Guide: {range_strs[0]} is non-canon filler]"
            return f"[Filler Guide: {', '.join(range_strs)} are non-canon fillers]"
        return None

    for r_start, r_end in ranges:
        if target_ep < r_start and (r_start - target_ep) <= 10:
            if r_start == r_end:
                return f"[Upcoming Filler Episode: Ep {r_start}]"
            return f"[Upcoming Filler Arc: Episodes {r_start}–{r_end}]"

    return None


def build_expired_trackers_notice(user: dict | None) -> str | None:
    if not user:
        return None

    now = time.time()
    grace_period = 7 * 86400  # 7 days in seconds
    expired_names = []

    trackers = [
        ("AniList", "anilist_token_expired", "anilist_expired_at"),
        ("MyAnimeList", "mal_token_expired", "mal_expired_at"),
        ("Simkl", "simkl_token_expired", "simkl_expired_at"),
    ]

    if user.get("kitsu_link_id"):
        from app.services.db.kitsu_grants import get_kitsu_grant

        grant = get_kitsu_grant(user, {"token_expired": 1, "expired_at": 1})
        if grant and grant.get("token_expired"):
            expired_at = grant.get("expired_at")
            if expired_at is None or (now - float(expired_at)) <= grace_period:
                expired_names.append("Kitsu")

    for name, flag_key, timestamp_key in trackers:
        if user.get(flag_key):
            expired_at = user.get(timestamp_key)
            if expired_at is None or (now - float(expired_at)) <= grace_period:
                expired_names.append(name)

    if not expired_names:
        return None

    if len(expired_names) == 1:
        trackers_str = expired_names[0]
        session_word = "session has"
    elif len(expired_names) == 2:
        trackers_str = f"{expired_names[0]} & {expired_names[1]}"
        session_word = "sessions have"
    else:
        trackers_str = f"{', '.join(expired_names[:-1])} & {expired_names[-1]}"
        session_word = "sessions have"

    return f"Your {trackers_str} {session_word} expired. You can re-login via the website."

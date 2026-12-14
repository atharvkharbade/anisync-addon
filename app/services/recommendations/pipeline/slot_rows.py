"""Build materialized rows for candidate seeds and all currently assigned seeds."""

from dataclasses import dataclass
from datetime import UTC, datetime

import httpx

from app.api.anilist import AnilistRecommendationDeferred
from app.services.recommendations.fetchers import (
    MalBudget,
    get_anilist_recommendations_bulk,
    get_mal_recommendations_for_id,
)
from app.services.recommendations.filters import matches_filters
from app.services.recommendations.history import ID_FIELDS
from app.services.recommendations.profile import (
    Vector,
    activity_date,
    build_profile,
    item_weight,
    profile_score,
    sample_history,
)
from app.services.recommendations.jikan_source import current_budget, jikan_seed_recommendations
from app.services.recommendations.shared_cache import get_features, mark_degraded
from app.routes.catalog.sorting.content_filters import excluded_by_user
from app.services.recommendations.slots import MIN_SLOT_ITEMS, identities

from .candidates import (
    ANILIST_SLOT_LIMIT,
    CANDIDATES_PER_SEED,
    anime_candidate,
    community_candidates,
    fallback_items,
    franchise_groups,
    hydrate_candidates,
    known_mal_mappings,
    prepared_items,
)
from .top_picks import discover_top_picks, seasons

SLOT_SEED_COUNT = 6
# A slot row needs enough titles to be worth a named row.
# Specials, OVAs and shorts make poor "Because you watched" seeds.
SEED_EXCLUDED_FORMATS = {"SPECIAL", "OVA", "MUSIC", "TV_SHORT"}


@dataclass
class PreparedSeeds:
    top_rows: list[list[dict]]
    favorite_rows: list[list[dict]]
    discovered: list[dict]
    fallbacks: list[dict]
    slot_candidates: list[dict]
    assigned_rows: list[dict]
    features: dict[int, dict]
    profile: Vector


def _assigned_history(assigned: list[dict], history: list[dict]) -> list[dict]:
    result = []
    for row in assigned:
        stored = {field: row.get(f"seed_{field}") for field in ID_FIELDS}
        current = next((show for show in history if identities(show) & identities(row)), None)
        if current is None:
            result.append({**stored, "title": row.get("title"), "is_adult": row.get("is_adult")})
        else:
            result.append({**stored, **{key: value for key, value in current.items() if value is not None}})
    return result


async def _history_features(history: list[dict]) -> dict[int, dict]:
    mal_ids = list(
        dict.fromkeys(int(row["mal_id"]) for row in history if row.get("mal_id") and not row.get("anilist_id"))
    )
    mappings = known_mal_mappings(mal_ids)
    unresolved = [mid for mid in mal_ids if not (mappings.get(mid) or {}).get("anilist_id")]
    by_mal = await get_features(unresolved, by_mal=True, max_batches=1)
    features = {media["id"]: media for media in by_mal.values()}
    for row in history:
        mid = int(row.get("mal_id") or 0)
        if not row.get("anilist_id"):
            aid = (mappings.get(mid) or {}).get("anilist_id") or (by_mal.get(mid) or {}).get("id")
            if aid:
                row["anilist_id"] = str(aid)
    missing = [
        int(row["anilist_id"]) for row in history if row.get("anilist_id") and int(row["anilist_id"]) not in features
    ]
    features.update(await get_features(missing))
    return features


def _new_slot_seeds(
    ranked: list[dict], features: dict[int, dict], franchises: dict[int, int], hide_nsfw: bool
) -> list[dict]:
    seeds = {}
    for show in ranked:
        aid = int(show.get("anilist_id") or 0)
        media = features.get(aid)
        if show.get("status") not in {"completed", "watching"} or not media:
            continue
        if media.get("format") in SEED_EXCLUDED_FORMATS:
            continue
        if hide_nsfw and (show.get("is_adult") or media.get("isAdult")):
            continue
        seeds.setdefault(franchises.get(aid, aid), show)
        if len(seeds) == SLOT_SEED_COUNT:
            break
    return list(seeds.values())


def _slot_row(
    seed: dict, items: list[dict], features: dict[int, dict], profile: Vector, franchises: dict[int, int]
) -> dict:
    seed_id = int(seed.get("anilist_id") or 0)
    media = features.get(seed_id) or {}
    group = franchises.get(seed_id)
    eligible = (
        [
            item
            for item in items
            # Lite titles (MAL/Jikan data only) have no AniList ID but a franchise of their own.
            if (item.get("anilist_id") or item.get("lite"))
            and item.get("franchise") is not None
            and item["franchise"] != group
            and not (identities(item) & identities(seed))
        ]
        if group is not None
        else []
    )
    ranked = sorted(
        eligible,
        key=lambda item: (
            -(0.6 * item["votes"] + 0.4 * profile_score(profile, features.get(int(item["anilist_id"] or 0), {})))
        ),
    )
    return {
        **{f"seed_{key}": seed.get(key) for key in ID_FIELDS},
        "title": seed.get("title") or "",
        "titles": media.get("title") or {},
        "verb": "loved" if (seed.get("rating") or 0) >= 8 else "watched",
        "is_adult": bool(seed.get("is_adult") or media.get("isAdult")),
        "franchise": group,
        "items": ranked[:30],
    }


def _unwatched(group: list[dict], watched: tuple[set, set, set, set], filter_watched: bool) -> list[dict]:
    """Drop known list entries before the shortlist, so watched titles don't use up its places."""
    if not filter_watched:
        return group
    return [
        row
        for row in group
        if not (row.get("anilist_id") and str(row["anilist_id"]) in watched[1])
        and not (row.get("mal_id") and str(row["mal_id"]) in watched[0])
    ]


def _shortlist(group: list[dict]) -> list[dict]:
    ranked = sorted(group, key=lambda item: -item["votes"])
    by_source = [[row for row in ranked if row["source"] == source][:3] for source in ("anilist", "mal")]
    both = [row for provider in by_source for row in provider]
    return (both + [row for row in ranked if row not in both])[:CANDIDATES_PER_SEED]


async def prepare_seed_recommendations(
    user: dict,
    history: dict,
    watched: tuple[set, set, set, set],
    assigned: list[dict],
    fallbacks: list[dict],
    *,
    want_slots: bool = True,
) -> PreparedSeeds:
    now = datetime.now(UTC)
    hide_nsfw = user.get("hide_nsfw", True)
    history_rows = list(history.values())
    pinned = _assigned_history(assigned, history_rows)
    sample = sample_history(history_rows, now, hide_nsfw=hide_nsfw, limit=200 - len(pinned))
    features = await _history_features([*pinned, *sample])
    by_weight = sorted(
        (show for show in sample if item_weight(show, now) > 0),
        key=lambda show: (item_weight(show, now), activity_date(show)),
        reverse=True,
    )
    profile = build_profile(sample, features, now, hide_nsfw=hide_nsfw)
    franchises = franchise_groups(features)
    new_seeds = _new_slot_seeds(by_weight, features, franchises, hide_nsfw) if want_slots else []
    generic_pool = [
        show
        for show in by_weight
        if show["status"] in {"completed", "watching", "on_hold"}
        and not (hide_nsfw and features.get(int(show.get("anilist_id") or 0), {}).get("isAdult"))
    ]
    if not generic_pool:
        generic_pool = [show for show in by_weight if show["status"] == "planning"]
    favorites_count = min(8, max(1, len(generic_pool) // 2))
    favorite_seeds = generic_pool[:favorites_count]
    candidates = [*favorite_seeds, *(show for show in new_seeds if show not in favorite_seeds)]
    seeds = [*candidates, *(show for show in generic_pool if show not in candidates)][:ANILIST_SLOT_LIMIT]
    seeds = [*pinned, *(show for show in seeds if not any(identities(show) & identities(old) for old in pinned))]
    anilist_ids = list(dict.fromkeys(int(show["anilist_id"]) for show in seeds if show.get("anilist_id")))
    filter_watched = user.get("recommendations_filter_watched", True)

    def wants_more(recs: list[dict]) -> bool:
        # Heavy watchers have seen most of a seed's first page; read on until it has fresh titles.
        unseen = [
            rec for rec in recs
            if (media := rec.get("mediaRecommendation") or {}).get("id")
            and str(media["id"]) not in watched[1]
            and not (media.get("idMal") and str(media["idMal"]) in watched[0])
        ]
        return len(unseen) < CANDIDATES_PER_SEED

    try:
        al_recs = await get_anilist_recommendations_bulk(
            None, anilist_ids, by_seed=True, wants_more=wants_more if filter_watched else None,
        )
        anilist_down = False
    except (AnilistRecommendationDeferred, httpx.HTTPError):
        # Build from MAL, then Jikan, instead of skipping the whole rebuild.
        mark_degraded("anilist_seeds")
        al_recs = {}
        anilist_down = True
    mal_seeds = [*pinned, *new_seeds, *generic_pool[:5]]
    mal_ids = list(dict.fromkeys(show["mal_id"] for show in mal_seeds if show.get("mal_id")))
    token = None
    if user.get("mal_access_token") and user.get("mal_enabled", True):
        from app.services.db.tokens import get_or_refresh_mal_token

        # The history read may just have refreshed it, so the loaded user's token can be stale.
        token = (await get_or_refresh_mal_token(str(user["uid"])) if user.get("uid") else None) or user["mal_access_token"]
    mal_budget = MalBudget()
    if anilist_down:
        # Every seed then relies on MAL: ask for all of them, in seed order (Favorites seeds come
        # first), with room for each one.
        mal_ids = list(dict.fromkeys([*(show["mal_id"] for show in seeds if show.get("mal_id")), *mal_ids]))
        mal_budget.calls = max(mal_budget.calls, len(mal_ids))
    mal_recs = {mid: await get_mal_recommendations_for_id(token, mid, mal_budget) for mid in mal_ids}
    if anilist_down:
        jikan_budget = current_budget()  # shared with the rebuild's Jikan searches
        seen_mal = watched[0] if filter_watched else set()
        for mid in mal_ids:
            if not mal_recs.get(mid):
                mal_recs[mid] = await jikan_seed_recommendations(str(mid), seen_mal, jikan_budget)
    groups = [
        community_candidates(
            al_recs.get(int(seed.get("anilist_id") or 0), []),
            mal_recs.get(seed.get("mal_id"), []),
        )
        for seed in seeds
    ]
    # Give both providers room in the per-seed shortlist before hydrating.
    groups = [_shortlist(_unwatched(group, watched, filter_watched)) for group in groups]
    try:
        discovered, seasonal = await discover_top_picks(
            profile, now, hide_nsfw=hide_nsfw, listed=watched[1] if filter_watched else frozenset(),
        )
    except (AnilistRecommendationDeferred, httpx.HTTPError):
        mark_degraded("discovery")
        discovered, seasonal = [], []
    discover_group = [
        *(anime_candidate(media, "discovery") for media in discovered),
        *(anime_candidate(media, "seasonal") for media in seasonal),
    ]
    features.update({media["id"]: media for media in [*discovered, *seasonal]})
    # Drop listed titles before taking 30, or heavy watchers get 30 shows they've already seen.
    fallback_group = [
        {"source": "fallback", "media": {}, "anilist_id": int(item["anilist_id"]), "mal_id": None}
        for item in fallbacks
        if item.get("anilist_id") and not (filter_watched and str(item["anilist_id"]) in watched[1])
    ][:30]
    await hydrate_candidates([*groups, discover_group, fallback_group], features)
    franchises = franchise_groups(features)
    # Sequels and spin-offs of anything on the user's lists are not new recommendations.
    listed_franchises = (
        {franchises[aid] for show in history_rows if (aid := int(show.get("anilist_id") or 0)) in franchises}
        if filter_watched
        else set()
    )

    def fresh(item: dict) -> bool:
        return item.get("franchise") is None or item["franchise"] not in listed_franchises

    recent = set(seasons(now))
    rows = []
    for seed, group in zip(seeds, groups, strict=True):
        items = [
            item
            for item in prepared_items(group, features, franchises, user)
            if matches_filters(item, user, watched, strict_metadata=True) and fresh(item)
            and not excluded_by_user(item, user)
        ]
        for item in items:
            media = features.get(int(item.get("anilist_id") or 0), {})
            item["seasonal"] = (media.get("seasonYear"), media.get("season")) in recent
        rows.append((seed, items))

    def to_slot(seed, items):
        return _slot_row(seed, items, features, profile, franchises)

    assigned_rows = [to_slot(seed, items) for seed, items in rows[: len(pinned)]]
    by_seed = [(seed, items) for seed, items in rows if any(identities(seed) & identities(show) for show in new_seeds)]
    seed_order = [identities(show) for show in new_seeds]
    by_seed.sort(key=lambda pair: next(i for i, ids in enumerate(seed_order) if ids & identities(pair[0])))
    candidates = [
        row for row in (to_slot(seed, items) for seed, items in by_seed)
        if len(row["items"]) >= MIN_SLOT_ITEMS
        # The row is named after its seed, so a hidden word there would still show.
        and not excluded_by_user({"name": row["title"], "title_obj": row["titles"]}, user)
    ]
    top_ids = set().union(*(identities(seed) for seed in generic_pool))
    favorite_ids = set().union(*(identities(seed) for seed in favorite_seeds))
    ready_fallbacks = [item for item in fallback_items(fallbacks, features, franchises, user) if fresh(item)]
    for item in ready_fallbacks:
        media = features.get(int(item.get("anilist_id") or 0), {})
        item["seasonal"] = (media.get("seasonYear"), media.get("season")) in recent
    return PreparedSeeds(
        top_rows=[items for seed, items in rows if identities(seed) & top_ids],
        favorite_rows=[items for seed, items in rows if identities(seed) & favorite_ids],
        discovered=[
            item
            for item in prepared_items(discover_group, features, franchises, user)
            if matches_filters(item, user, watched, strict_metadata=True) and fresh(item)
        ],
        fallbacks=ready_fallbacks,
        slot_candidates=candidates,
        assigned_rows=assigned_rows,
        features=features,
        profile=profile,
    )

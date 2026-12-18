from datetime import UTC, datetime

from app.lib.log import get_logger
from app.routes.catalog.sorting.content_filters import shown_in_catalogs
from app.services.recommendations.ai_enhancer import (
    enhance_recommendations_with_deepseek,
    enhance_recommendations_with_gemini,
)
from app.services.recommendations.cache import (
    CACHE_SCHEMA_VERSION,
    is_fresh,
    recommendation_signature,
    recommendations_cache_collection,
    rotation_due,
    rotation_signature,
)
from app.services.recommendations.history import fetch_user_watchlist_history
from app.services.recommendations.shared_cache import degraded_reasons
from app.services.recommendations.slots import identities, publish_slot_snapshot, union_slot_items, visible_slot_ids
from app.services.recommendations.themes import publish_theme_map, read_theme_map, visible_theme_ids

from .padding import apply_sorting_order
from .slot_rows import prepare_seed_recommendations
from .theme_rows import refresh_theme_rows
from .top_picks import diverse_top_picks, eligible_fallbacks, rank_favorites, rank_top_picks

logger = get_logger("recs")


async def _promote_candidates(user: dict, history: list[dict], groups: dict[str, list[dict]]) -> dict[str, list[dict]]:
    gemini_key = (user.get("gemini_api_key") or "").strip()
    deepseek_key = (user.get("deepseek_api_key") or "").strip()
    if not user.get("enable_ai_recommendations", bool(gemini_key or deepseek_key)):
        return groups
    if (user.get("ai_provider") or "gemini").lower() == "deepseek" and deepseek_key:
        return await enhance_recommendations_with_deepseek(deepseek_key, history, groups)
    if gemini_key:
        return await enhance_recommendations_with_gemini(gemini_key, history, groups)
    return groups


FAVORITES_MIN = 15


def fill_favorites(own: list[dict], shown: list[dict], fallback_pool: list[dict]) -> list[dict]:
    """Favorites without Top Picks' titles, padded to 15 when short."""
    def unshown(item):
        return len(union_slot_items([shown, [item]])) > len(shown)

    favorites = [item for item in own if unshown(item)]
    if len(favorites) >= FAVORITES_MIN:
        return favorites
    pool = [item for item in fallback_pool if unshown(item)]
    fresh = pool[FAVORITES_MIN:] + pool[:FAVORITES_MIN]
    # Still short (thin data, AniList down): repeat its own Top Picks titles rather than show a
    # near-empty row.
    return union_slot_items([favorites, fresh, own])[:FAVORITES_MIN]


async def _update_recommendations_cache_impl(user_id: str, force: bool = False, *, lease_owner: str | None = None):
    import app.services.recommendations.pipeline as pipeline_pkg

    user = pipeline_pkg.get_user(user_id)
    if not user or user.get("is_guest") or not user.get("enable_recommendations", False) or not lease_owner:
        return
    existing = recommendations_cache_collection.find_one({"uid": user_id}) or {}
    signature = recommendation_signature(user)
    if not force and is_fresh(existing, signature=signature):
        return
    rotation = rotation_signature(user)

    history, *watched_sets = await fetch_user_watchlist_history(user, user_id)
    if getattr(history, "failed", False) and existing.get("rec_items"):
        # Without the user's list, watched titles would slip into fresh rows; keep the current ones
        # and leave the cache stale so the next request retries.
        logger.info("Recommendation rebuild postponed: a tracker list could not be read")
        return
    watched = tuple(watched_sets)
    fallbacks = pipeline_pkg.get_popular_fallbacks()
    slots = list((existing.get("slot_map") or {}).values())
    prepared = await prepare_seed_recommendations(
        user,
        history,
        watched,
        slots,
        fallbacks,
        want_slots=bool(visible_slot_ids(user)),
    )

    top_picks = rank_top_picks(prepared.top_rows, prepared.discovered, prepared.features, prepared.profile)
    favorites = rank_favorites(prepared.favorite_rows, prepared.features, prepared.profile)
    # Apply one optional stable promotion per group before choosing the final diverse row.
    groups = {"top_picks": top_picks, "loved_items": favorites}
    slot_rows = [*prepared.assigned_rows, *prepared.slot_candidates]
    groups.update({f"slot_{index}": row["items"] for index, row in enumerate(slot_rows)})
    history_by_rating = sorted(
        (row for row in history.values() if not row.get("playback_only")),
        key=lambda row: row.get("rating") or 0, reverse=True,
    )
    # Generated slot groups can reveal their seed even when the seed is omitted from the prompt.
    playback_ids = set().union(*(identities(row) for row in history.values() if row.get("playback_only")))
    ai_groups = {
        key: value for key, value in groups.items()
        if not key.startswith("slot_") or not identities(slot_rows[int(key[5:])]) & playback_ids
    }
    if user.get("hide_nsfw", True):
        history_by_rating = [row for row in history_by_rating if not row.get("is_adult")]
    if history_by_rating or not playback_ids:
        groups.update(await _promote_candidates(user, history_by_rating, ai_groups))
    for index, row in enumerate(slot_rows):
        row["items"] = groups[f"slot_{index}"]

    # Drop what the catalog's hide filters would remove, so the padding below fills the gap.
    today = datetime.now(UTC).date()
    for key in ("top_picks", "loved_items"):
        groups[key] = [item for item in groups[key] if shown_in_catalogs(item, user, today)]
    fallback_pool = [
        item for item in eligible_fallbacks(prepared.fallbacks, user, watched) if shown_in_catalogs(item, user, today)
    ]
    top_picks = diverse_top_picks(groups["top_picks"], fallback_pool)
    # Each title appears in one generic row only; Top Picks keeps it.
    shown = union_slot_items([top_picks])
    favorites = fill_favorites(groups["loved_items"], shown, fallback_pool)

    sorting = user.get("rec_sorting_order", "default")
    fields = {
        "schema_version": CACHE_SCHEMA_VERSION,
        "settings_signature": signature,
        "rec_items": apply_sorting_order(top_picks, sorting)[:30],
        "loved_items": apply_sorting_order(favorites, sorting)[:30],
        # Non-empty when some AniList data was missing; such a rebuild goes stale sooner.
        "degraded": degraded_reasons(),
        "rotation_signature": rotation,
    }
    now = datetime.now(UTC)
    complete = getattr(history, "complete", True)
    rotating = complete and rotation_due(existing, rotation, now)
    if rotating:
        # Publish the rotation request with the new candidates. A failed or
        # incomplete-history rebuild leaves the old rows and rotation clock intact.
        fields["rotate_pending"] = False
        fields["rotate_requested_at"] = now
        fields["last_rotated_at"] = now
    elif not existing.get("last_rotated_at"):
        fields["last_rotated_at"] = existing.get("rotate_requested_at") or existing.get("last_updated") or now
    from app.services.nuvio_catalog_push import seed_names

    seed_names(user, existing.get("slot_map") or {})
    published = publish_slot_snapshot(
        user_id, lease_owner, fields, history, prepared.slot_candidates, prepared.assigned_rows
    )
    if published is None:
        return {}
    counts = {"anisync_rec": len(fields["rec_items"]), "anisync_loved": len(fields["loved_items"])}
    counts.update({key: len(row["items"]) for key, row in published["slot_map"].items()})
    # Titles shown from MAL/Jikan data only; logged so beta shows when the backups fill rows.
    if lite := sum(bool(item.get("lite")) for row in published["slot_map"].values() for item in row["items"]):
        counts["lite_titles"] = lite
    if active_themes := visible_theme_ids(user):
        try:
            previous = read_theme_map(user_id)
            other_items = [
                *fields["rec_items"], *fields["loved_items"],
                *(item for slot in visible_slot_ids(user)
                  for item in (published["slot_map"].get(slot) or {}).get("items", [])),
            ]
            refreshed = await refresh_theme_rows(
                user, previous, history, watched, prepared, other_items, rotate=rotating,
            )
            if publish_theme_map(user_id, lease_owner, signature, previous, refreshed):
                counts.update({key: len(refreshed[key]["items"]) for key in active_themes if key in refreshed})
        except Exception as error:
            logger.warning("Theme rows could not be refreshed: %s", type(error).__name__)
    return counts

"""
Recommendations Subpackage for AniSync.
Provides personalized anime recommendations from tracker history and shared anime features.
"""

from app.services.recommendations.ai_enhancer import enhance_recommendations_with_gemini
from app.services.recommendations.cache import (
    POPULAR_FALLBACKS,
    get_cached_recommendations,
    get_popular_fallbacks,
    popular_fallbacks_collection,
    popular_fallbacks_loop,
    recommendations_cache_collection,
    request_row_refresh,
    trigger_popular_fallbacks_update_background,
    trigger_recommendation_update_background,
    update_popular_fallbacks_cache,
    update_recommendations_cache,
)
from app.services.recommendations.engine import (
    _update_recommendations_cache_impl,
    fetch_user_watchlist_history,
)
from app.services.recommendations.fetchers import (
    get_anilist_recommendations_bulk,
    get_mal_recommendations_for_id,
)
from app.services.recommendations.utils import clean_html, is_proper_anime, normalize_user_status

__all__ = [
    "clean_html",
    "is_proper_anime",
    "normalize_user_status",
    "get_mal_recommendations_for_id",
    "get_anilist_recommendations_bulk",
    "enhance_recommendations_with_gemini",
    "fetch_user_watchlist_history",
    "_update_recommendations_cache_impl",
    "update_recommendations_cache",
    "get_cached_recommendations",
    "request_row_refresh",
    "trigger_recommendation_update_background",
    "get_popular_fallbacks",
    "update_popular_fallbacks_cache",
    "popular_fallbacks_loop",
    "trigger_popular_fallbacks_update_background",
    "POPULAR_FALLBACKS",
    "recommendations_cache_collection",
    "popular_fallbacks_collection",
]

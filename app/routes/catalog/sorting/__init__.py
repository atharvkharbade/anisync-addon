"""
Sorting and filtering package for AniSync catalogs and watchlists.
"""

from .content_filters import apply_content_filters
from .dubs import apply_catalog_dub_filter, prefilter_dubbed_entries
from .metadata import extract_item_metadata_fields
from .preferences import (
    get_allowed_sorts_for_catalog,
    get_catalog_sorting,
    is_catalog_dubbed_enabled,
    is_catalog_shuffle_enabled,
    resolve_title_lang,
)
from .sorter import shuffle_catalog_items, sort_watchlist_items

__all__ = [
    "apply_catalog_dub_filter",
    "prefilter_dubbed_entries",
    "apply_content_filters",
    "extract_item_metadata_fields",
    "get_allowed_sorts_for_catalog",
    "get_catalog_sorting",
    "is_catalog_dubbed_enabled",
    "is_catalog_shuffle_enabled",
    "resolve_title_lang",
    "shuffle_catalog_items",
    "sort_watchlist_items",
]

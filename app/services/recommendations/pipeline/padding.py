def apply_sorting_order(metas: list[dict], rec_sorting_order: str = "default") -> list[dict]:
    """
    Applies series_first or movies_first ordering to recommendation rows.
    """
    if rec_sorting_order == "series_first":
        return sorted(metas, key=lambda x: 0 if x.get("type") == "series" else 1)
    elif rec_sorting_order == "movies_first":
        return sorted(metas, key=lambda x: 0 if x.get("type") == "movie" else 1)
    return metas

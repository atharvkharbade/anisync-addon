"""AniList cover picking and Kitsu image safety.

AniList's ``coverImage.large`` is really their 230px "medium" file; only ``extraLarge``
(``/cover/large/``, ~460px) stays sharp once a phone stretches it across a card.
"""

_SMALL = "/media/anime/cover/medium/"
_FULL = "/media/anime/cover/large/"


def hd_cover_url(url: str | None) -> str:
    """Upgrade an AniList cover URL to the extraLarge file (also fixes URLs cached before the switch).

    Only "bx" covers have a /cover/large/ file; older "b" covers 404 there, so they keep their URL.
    """
    if not url:
        return ""
    if "anilistcdn" in url and _SMALL in url and url.rsplit("/", 1)[-1].startswith("bx"):
        return url.replace(_SMALL, _FULL, 1)
    return url


def best_cover(cover: dict | str | None) -> str:
    """Return the largest cover from an AniList ``coverImage`` dict (or an already-flattened URL)."""
    if isinstance(cover, str):
        return hd_cover_url(cover)
    cover = cover or {}
    return hd_cover_url(cover.get("extraLarge") or cover.get("large") or cover.get("medium") or "")


def is_expiring_url(url: str | None) -> bool:
    """True for pre-signed storage links (Kitsu's newer uploads expire 15 minutes after signing)."""
    return bool(url) and ("X-Amz-Expires=" in url or "X-Amz-Signature=" in url)


def stable_image(images: dict | str | None, *sizes: str) -> str:
    """First image URL (by size preference) that will not expire; "" if every candidate is a signed link."""
    if isinstance(images, str):
        return "" if is_expiring_url(images) else images
    if not isinstance(images, dict):
        return ""
    for size in sizes or ("original", "large", "medium", "small", "tiny"):
        url = images.get(size)
        if isinstance(url, str) and url and not is_expiring_url(url):
            return url
    return ""

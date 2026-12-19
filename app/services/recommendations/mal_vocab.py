"""MAL genre/theme names in AniList's vocabulary.

MAL API v2 lists genres, themes and demographics together under ``genres``. AniList keeps a short
genre list and puts the rest in tags, so lite candidates (MAL/Jikan data only) are split the same way
for filters and theme rows.
"""

from app.lib.anilist_vocab import ANILIST_GENRES

# MAL name -> AniList genre, where MAL files an AniList genre under another name or as a theme.
_GENRE_ALIASES = {"Suspense": "Thriller", "Hentai": "Hentai"}
# MAL name -> AniList tag, where the names differ.
_TAG_ALIASES = {
    "Boys Love": "Boys' Love",
    "Girls Love": "Yuri",
    "CGDCT": "Cute Girls Doing Cute Things",
    "Love Polygon": "Love Triangle",
    "Gourmet": "Food",
    "Idols (Female)": "Idol",
    "Idols (Male)": "Idol",
    "Combat Sports": "Martial Arts",
    "Medical": "Medicine",
    "Video Game": "Video Games",
    "Magical Sex Shift": "Gender Bending",
    "Anthropomorphic": "Anthropomorphism",
    "Gag Humor": "Slapstick",
}
# Labels that describe neither content nor theme.
_IGNORED = {"Award Winning", "Avant Garde", "Erotica"}
LITE_TAG_RANK = 70


def split_mal_genres(names: list[str]) -> tuple[list[str], list[dict]]:
    """``(AniList genres, AniList-style tags)`` from MAL genre/theme/demographic names."""
    genres, tags = [], []
    for name in dict.fromkeys(names):
        if name in _IGNORED:
            continue
        genre = _GENRE_ALIASES.get(name) or (name if name in ANILIST_GENRES else None)
        if genre:
            genres.append(genre)
        else:
            tags.append({"name": _TAG_ALIASES.get(name, name), "rank": LITE_TAG_RANK})
    return genres, tags


# MAL genre/theme/demographic IDs, read from Jikan /genres/anime on 2026-12-14.
MAL_GENRE_IDS = {
    "Action": 1, "Adult Cast": 50, "Adventure": 2, "Anthropomorphic": 51, "Avant Garde": 5, "Award Winning": 46,
    "Boys Love": 28, "CGDCT": 52, "Childcare": 53, "Combat Sports": 54, "Comedy": 4, "Crossdressing": 81,
    "Delinquents": 55, "Detective": 39, "Drama": 8, "Ecchi": 9, "Educational": 56, "Erotica": 49, "Fantasy": 10,
    "Gag Humor": 57, "Girls Love": 26, "Gore": 58, "Gourmet": 47, "Harem": 35, "Hentai": 12,
    "High Stakes Game": 59, "Historical": 13, "Horror": 14, "Idols (Female)": 60, "Idols (Male)": 61,
    "Isekai": 62, "Iyashikei": 63, "Josei": 43, "Kids": 15, "Love Polygon": 64, "Love Status Quo": 74,
    "Magical Sex Shift": 65, "Mahou Shoujo": 66, "Martial Arts": 17, "Mecha": 18, "Medical": 67, "Military": 38,
    "Music": 19, "Mystery": 7, "Mythology": 6, "Organized Crime": 68, "Otaku Culture": 69, "Parody": 20,
    "Performing Arts": 70, "Pets": 71, "Psychological": 40, "Racing": 3, "Reincarnation": 72,
    "Reverse Harem": 73, "Romance": 22, "Samurai": 21, "School": 23, "Sci-Fi": 24, "Seinen": 42, "Shoujo": 25,
    "Shounen": 27, "Showbiz": 75, "Slice of Life": 36, "Space": 29, "Sports": 30, "Strategy Game": 11,
    "Super Power": 31, "Supernatural": 37, "Survival": 76, "Suspense": 41, "Team Sports": 77, "Time Travel": 78,
    "Urban Fantasy": 82, "Vampire": 32, "Video Game": 79, "Villainess": 83, "Visual Arts": 80, "Workplace": 48,
}


def _anilist_names() -> dict[str, int]:
    names: dict[str, list[int]] = {}
    for mal_name, mal_id in MAL_GENRE_IDS.items():
        if mal_name in _IGNORED:
            continue
        anilist = _GENRE_ALIASES.get(mal_name) or _TAG_ALIASES.get(mal_name) or mal_name
        names.setdefault(anilist, []).append(mal_id)
    # A name two MAL IDs share (Idols female/male) has no single match; leave it out.
    return {name: ids[0] for name, ids in names.items() if len(ids) == 1}


# AniList genre or tag name -> MAL ID for Jikan searches.
ANILIST_TO_MAL_ID = _anilist_names()


def mal_id_for(anilist_name: str) -> int | None:
    return ANILIST_TO_MAL_ID.get(anilist_name)

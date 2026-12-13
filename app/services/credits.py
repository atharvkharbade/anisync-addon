"""Services AniSync relies on, shown on the /about page.

Keep this list in step with the code: add a row when a new service starts
supplying data, and drop it when the service is no longer called.
"""

PROJECT_LINKS = (
    {
        "label": "Source code",
        "help": "AniSync is open source on GitHub.",
        "url": "https://github.com/atharvkharbade/anisync-addon",
        "icon": "fa-brands fa-github",
    },
    {
        "label": "What's New",
        "help": "Release notes for every version.",
        "url": "https://github.com/atharvkharbade/anisync-addon/releases",
        "icon": "fa-regular fa-bell",
    },
    {
        "label": "Report an issue",
        "help": "Found a bug or have an idea? Open an issue.",
        "url": "https://github.com/atharvkharbade/anisync-addon/issues",
        "icon": "fa-solid fa-circle-exclamation",
    },
    {
        "label": "Support AniSync",
        "help": "A solo project. Tips help cover hosting and time.",
        "url": "https://ko-fi.com/atharvkharbade",
        "icon": "fa-solid fa-mug-hot",
    },
)

CREDIT_GROUPS = (
    {
        "title": "Anime data",
        "items": (
            {"name": "AniList", "url": "https://anilist.co",
             "use": "Titles, descriptions, cast, studios, air times and discovery catalogs."},
            {"name": "MyAnimeList", "url": "https://myanimelist.net",
             "use": "Titles, scores, discovery catalogs and recap flags."},
            {"name": "Jikan", "url": "https://jikan.moe",
             "use": "Unofficial MyAnimeList API, used for episode lists, recap flags and cast."},
            {"name": "Kitsu", "url": "https://kitsu.app",
             "use": "Titles, descriptions, artwork and trailers, and the fallback when other sources miss something."},
            {"name": "ani.zip", "url": "https://api.ani.zip",
             "use": "Episode titles, thumbnails and season mapping."},
            {"name": "animefillerlist.com", "url": "https://www.animefillerlist.com",
             "use": "Filler and mixed canon/filler episodes."},
            {"name": "AnimeSchedule.net", "url": "https://animeschedule.net",
             "use": "Exact release times for airing episodes."},
            {"name": "MyDubList", "url": "https://github.com/Joelis57/MyDubList",
             "use": "Which shows have a dub in your language."},
        ),
    },
    {
        "title": "TV and film data",
        "items": (
            {"name": "TheTVDB", "url": "https://thetvdb.com/subscribe",
             "use": "Episode titles and screencaps, posters and backgrounds.",
             "notice": "Metadata provided by TheTVDB. Please consider adding missing information or subscribing."},
            {"name": "TMDB", "url": "https://www.themoviedb.org",
             "use": "Home release dates and streaming catalogs.",
             "notice": "This product uses the TMDB API but is not endorsed or certified by TMDB.",
             "logo": "https://www.themoviedb.org/assets/v4/logos/v2/blue_short-8e7b30f73a4020692ccca9c88bafe5dcb6f8a62a4c6bc55cd9ba82bb2cd95f6c.svg"},
            {"name": "JustWatch", "url": "https://www.justwatch.com",
             "use": "Which streaming services carry a show in your region, through TMDB."},
            {"name": "Cinemeta and Metahub", "url": "https://www.stremio.com",
             "use": "Stremio's metadata and image service, used as a fallback for episode stills."},
        ),
    },
    {
        "title": "Artwork",
        "items": (
            {"name": "Fanart.tv", "url": "https://fanart.tv",
             "use": "Backgrounds and logos."},
            {"name": "RPDB", "url": "https://ratingposterdb.com",
             "use": "Posters with ratings, with your own key."},
            {"name": "TOP Posters", "url": "https://top-posters.com",
             "use": "Posters with ratings, with your own key."},
        ),
    },
    {
        "title": "ID mapping",
        "items": (
            {"name": "ARM", "url": "https://arm.haglund.dev",
             "use": "Matches the same show across AniList, MyAnimeList, Kitsu and others."},
            {"name": "MAL-Sync", "url": "https://malsync.moe",
             "use": "Backup ID matching."},
            {"name": "Fribb's anime-lists", "url": "https://github.com/Fribb/anime-lists",
             "use": "Offline ID mapping to IMDb, TMDB and TheTVDB."},
        ),
    },
    {
        "title": "Trackers, apps and lists",
        "items": (
            {"name": "Simkl", "url": "https://simkl.com",
             "use": "Watch list and progress sync."},
            {"name": "MDBList", "url": "https://mdblist.com",
             "use": "Imported lists for custom catalogs."},
            {"name": "Stremio", "url": "https://www.stremio.com",
             "use": "Sign-in and the app AniSync runs in."},
            {"name": "Nuvio", "url": "https://nuvio.tv",
             "use": "Sign-in and the app AniSync runs in."},
        ),
    },
    {
        "title": "AI",
        "items": (
            {"name": "Google Gemini", "url": "https://ai.google.dev",
             "use": "Ranks recommendations and names theme rows, with your own key."},
            {"name": "DeepSeek", "url": "https://platform.deepseek.com",
             "use": "Ranks recommendations and names theme rows, with your own key."},
        ),
    },
)

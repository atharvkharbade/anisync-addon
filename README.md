<p align="center">
  <img src="docs/images/logo.png" width="120" alt="AniSync Logo" />
</p>

# AniSync - MyAnimeList, AniList, Simkl & Kitsu Tracker for Stremio & Nuvio

[![License](https://img.shields.io/badge/license-MIT-green)](LICENSE)
[![Python Version](https://img.shields.io/badge/python-3.12+-blue.svg?logo=python&logoColor=white)](https://python.org)
[![Quart Version](https://img.shields.io/badge/quart-0.20.0+-00b4d8.svg)](https://pgjones.gitlab.io/quart/)
[![Docker Support](https://img.shields.io/badge/docker-ready-2496ed.svg?logo=docker&logoColor=white)](https://www.docker.com)
[![Stremio Addon](https://img.shields.io/badge/stremio-addon-8a2be2.svg)](https://stremio.com)
[![Nuvio Addon](https://img.shields.io/badge/nuvio-addon-ff4500.svg)](https://nuvio.tv)
[![Ko-fi](https://img.shields.io/badge/Ko--fi-Support-ff5e5b.svg?logo=ko-fi&logoColor=white)](https://ko-fi.com/atharvkharbade)

> Sync your anime with MyAnimeList, AniList, Simkl and Kitsu. Your watchlists, personal recommendations and rich show pages, right in Stremio and Nuvio.

**AniSync** is an anime addon built for Stremio and Nuvio that connects your tracking accounts (**MyAnimeList**, **AniList**, **Simkl**, and **Kitsu**) in one place. It syncs what you watch back to your trackers, keeps your watchlists as rows on your home screen, marks new, filler and watched episodes, and gives you personalized recommendations and discovery catalogs.

> **Moving from `anisync.qzz.io`?** AniSync now lives at **[anisync.moe](https://anisync.moe)**. Open the configuration page there and install again. Your settings and trackers stay the same.

---

## 🌟 Features

### New in 2.0
* **Kitsu tracker**: Connect Kitsu alongside MyAnimeList, AniList, and Simkl.
* **Sign in with Stremio or Nuvio**: Link your app account to keep AniSync's rows and names up to date automatically, without reinstalling.
* **Watched threshold**: An episode only counts as watched once you pass a set point (75% by default, 50–95%), so skipping through or autoplay no longer marks it.
* **Two-way sync**: What you watch in Stremio or Nuvio is sent to your trackers, and episodes you mark on your trackers show as watched in the app.
* **Continue Watching sync**: Your resume points follow you between Stremio and Nuvio.
* **Smarter recommendations**: "Because you watched…" rows and themed rows built from your taste, with optional AI-designed themes.
* **More catalog sources**: AniList custom lists and favourites, Kitsu favourites, any public AniList or MAL list, AniList filtered searches, MDBList lists, and anime on your streaming services (TMDB, per region).
* **Better show pages**: Trailers, cast from the source you choose, clickable genres, studios and staff, and a "More like this" row.
* **Spoiler protection**: Blurs thumbnails and hides descriptions of episodes you haven't watched yet.
* **Episode tools**: `[Recap]` and `[Mixed]` tags, an option to skip filler and recap episodes, and exact release times.
* **Catalog filters**: Hide unreleased shows, exclude genres, tags or words, limit discovery to dubbed anime, and only show movies once they are out digitally.
* **Tracker compare**: See side by side where your trackers disagree (status, progress, score), so you can fix them.
* **New configuration page**: A redesigned setup with a two-step wizard, presets, search, and organized sections.

---

### Multi-Tracker Poster Badges & `NEW EPISODE` Overlays
When a new episode releases for a show you're watching, AniSync adds a `NEW EPISODE` indicator right on the poster. If you use multiple tracking services, it shows their logos side-by-side (MAL, AniList, Simkl, Kitsu) so you know where it's tracked.

You can choose between two clean styles in your settings:
* **Modern Design**: A `NEW EPISODE` pill at the top and the trackers in a pill at the bottom.
* **Classic Design**: A solid black bar across the bottom with tracker logos and `NEW EPISODE`.

Both styles work on portrait and landscape posters:

<table>
  <tr>
    <th width="50%">Modern Design</th>
    <th width="50%">Classic Design</th>
  </tr>
  <tr>
    <td><img src="docs/images/New_Episode_Overlay_Modern.png" alt="Modern poster badges" /></td>
    <td><img src="docs/images/New_Episode_Overlay_Classic.png" alt="Classic poster badges" /></td>
  </tr>
  <tr>
    <td><img src="docs/images/New_Episode_Overlay_Modern_Landscape.png" alt="Modern landscape poster badges" /></td>
    <td><img src="docs/images/New_Episode_Overlay_Classic_Landscape.png" alt="Classic landscape poster badges" /></td>
  </tr>
</table>

---

### Automatic Progress Sync
Watch an episode in Stremio or Nuvio and AniSync updates your progress on every connected tracker:
* **Watched Threshold**: Turn on **Playback events** in the Tracking section and an episode only counts once you pass a set point of it (75% by default, adjustable from 50% to 95%). No Stremio or Nuvio sign-in needed. On Nuvio this needs a beta build for now; otherwise AniSync syncs about two minutes after an episode starts.
* **Mark Watched in the App**: Marking an episode as watched in Stremio or Nuvio updates your trackers too.
* **Add Shows as You Watch**: Starting a show that isn't on your list adds it to your list.
* **Rewatches**: Playing episode 1 of a completed show starts a rewatch. You can turn this off.
* **Per-Tracker Control**: Choose which trackers receive progress updates.
* **Sign in with Stremio or Nuvio (optional)**: AniSync keeps your rows and their names up to date by itself, and episodes you've watched on your trackers show as watched in the app.
* **Continue Watching Sync**: Use both Stremio and Nuvio? Your resume points follow you between them.
* **Tracker Compare**: A read-only, side-by-side view of where your trackers disagree on status, progress, or score.

---

### Synchronized Watchlist Catalogs
Connect MyAnimeList, AniList, Simkl, and Kitsu at the same time. AniSync organizes your anime into unified rows on your home screen:
* **Combined Watchlists**: Merges your *Watching*, *Plan to Watch*, *Completed*, *On Hold*, and *Dropped* lists across all connected accounts.
* **Multi-Account Auto-Merge**: Automatically merges progress across trackers so everything stays up to date.

![Stremio Combined Catalogs](docs/images/Combined_Tracker_Watchlist.png)

---

### Universal Anime Search
Search for any anime directly inside Stremio or Nuvio:
* **Rich Metadata & Localized Titles**: Instant results with your selected language (English, Romaji, or Japanese).
* **Full Stream Compatibility**: Outputs native Kitsu IDs for reliable stream matching across scraper addons.
* **Custom Placement & Sorting**: Reorder the Search catalog or sort results chronologically by Release Date.
* **Works for Guest Users**: Search works without connecting a tracking account.

![Stremio Anime Search](docs/images/AniSync_Search.png)

---

### Personalized Anime Recommendations
Discover new anime right on your home screen based on what you enjoy:
* **Clear Reasons**: Every suggested anime explains why it's there (e.g. *"Inspired by your favorites: Hunter x Hunter"* or *"Popular Dark Fantasy based on your taste"*).
* **AI-boosted (DeepSeek & Google Gemini)**: Optionally add your own DeepSeek or Gemini API key to let AI design and name your themed rows.
* **Rows that follow your taste**: *Top Picks for You*, *Because you watched…* rows that rotate daily, and up to three themed rows (one genre plus one tag you enjoy).

Want the details? [How recommendations work](docs/RECOMMENDATIONS.md) explains where each row's titles come from, when rows change, and what happens when a source is down.

![Top Picks and Inspired by your Favorites rows](docs/images/Anime_Recommendations.png)

<p align="center"><b>"Because you watched…" rows</b></p>

![Because you watched rows](docs/images/Because_You_Watched.png)

<p align="center"><b>Themed rows built from your taste</b></p>

![Themed recommendation rows](docs/images/Theme_Rows.png)

---

### Rich Show Pages
Everything about a show in one place:
* **Clickable Genres, Studios, Cast and Staff**: Open any of them to browse related anime.
* **Cast From Your Chosen Source**: AniList, MAL, Kitsu, or Cinemeta.
* **Trailers** and a **More like this** row.
* **Progress and Countdown**: Your watch status, progress, and the next episode's release time at the top of the summary.

![AniSync show page in Stremio](docs/images/Show_Page.png)

---

### Filler, Recap & Mixed Episode Tags
Skip the non-canon episodes easily:
* **Episode Tags**: Adds `[Filler]`, `[Recap]`, and `[Mixed]` (part canon, part filler) tags next to episode titles, as in the screenshot above.
* **Filler Arc Warnings**: Shows a warning in the anime summary when you are in or approaching a filler arc (e.g. `[Current Filler Arc: Episodes 101–106]` or `[Upcoming Filler Arc: Episodes 101–106]`).
* **Skip Them Entirely**: Optionally hide filler, recap, or mixed episodes from the episode list.

---

### Episode Watched Indicators (`[Watched]`)
Shows a `[Watched]` tag next to episodes you have already finished based on your tracker progress, making it easy to see where you left off. If you sign in with Stremio or Nuvio, AniSync can also mark those episodes as watched in the app itself.

![Inline episode watched tag details](docs/images/Watched_Episode.png)

---

### Spoiler Protection
Blurs the thumbnails and hides the descriptions of episodes you haven't watched yet, based on your tracker progress, so an episode list never gives away what happens next. Turn it on for airing shows, finished shows, or all shows. Episodes you've already watched look normal.

![Spoiler protection on unwatched episodes](docs/images/Spoiler_Protection.png)

---

### Multi-Provider Metadata Engine
Choose where you want your anime summaries, ratings, and artwork to come from:
* **Kitsu (Default)**: Fast metadata with reliable stream matching.
* **MyAnimeList (MAL)**: Official MAL descriptions and community scores.
* **AniList**: AniList summaries, average ratings, and clean textless posters.
* **TheTVDB**: Episode titles, summaries, and thumbnails, with translations in many languages.
* **Custom**: Total freedom to independently choose your preferred source for **Series Synopsis**, **Episode Summaries** (AniZip / Kitsu / MAL / TheTVDB), **Cover Posters**, **Backdrop Wallpaper** (TheTVDB / Fanart.tv / Cinemeta / Kitsu / AniList / Simkl), and **Airing Countdowns**.

---

### Universal Title Language Localization
Switch anime and episode titles across the whole addon with one click:
* **English** (e.g. *Attack on Titan*, *Case Closed*)
* **Romaji** (e.g. *Shingeki no Kyojin*, *Meitantei Conan*)
* **Japanese / Native** (e.g. *進撃の巨人*, *名探偵コナン*)

Show pages can also use a different language for titles, synopses, and episode summaries: English, French, Spanish, German, Italian, Portuguese (Brazil and Portugal), Russian, Korean, Chinese, or Japanese. Missing translations fall back to English.

---

### Rich Discovery Catalogs
Explore curated anime rows. Pick where they come from: a blend of sources, AniList only, or MAL only.
* **Spotlight**: Featured highlights and top picks.
* **Weekly Release Calendar**: What airs today or on any day of the week, with release times.
* **Seasonal Showcase**: The current season, next season, upcoming shows, or any past season.
* **Trending**: Shows gaining popularity right now.
* **Top Airing**: Highest-rated anime airing this season.
* **Highest Rated**: The highest-rated anime of all time.
* **Most Popular**: The most watched anime across trackers.
* **Genre, Studio and People**: Browse by genre, or open a studio or staff member from a show page.
* **Streaming Services**: Anime available on the streaming services you pick, in your region.
* **Custom Catalogs**: Build your own rows from AniList searches, public lists, MDBList, or "started in the last N days" ranges.
* **Dubbed Only**: Limit discovery rows to anime dubbed in English, Spanish, French, German, Portuguese, or Italian.

![Discovery catalogs](docs/images/Discovery_Catalogs.png)

---

### Progress Tracking & Airing Countdowns in Synopsis
Shows your watch progress and upcoming release countdowns directly in the anime synopsis:
* **Tracking Status**: Prepends your current watch status, episode progress, and rating (e.g. `[Status: Watching • Progress: 9/12 Ep]`).
* **Next Airing Countdown**: Prepends live release countdowns for upcoming episodes and movies (e.g. `[Next Airing: Episode 10 releases in 23h]`).

---

### Custom Poster Art & Shapes
* **Poster Shapes**: Choose between standard portrait (3:4) and widescreen landscape (16:9) poster orientations.
* **High-Res Artwork**: Crisp posters from AniList, MAL, and Kitsu.
* **RPDB & TopPosters Integration**: Add your RPDB or TopPosters API key to overlay rating badges and poster art.
* **Custom Poster Endpoints**: Works with external poster proxies (like BetterPosters) with dynamic `{shape}` and `{endpoint}` placeholder support.

---

### Catalog Customization & Sorting
* **Custom Catalog Names**: Rename any catalog to whatever title you prefer.
* **Per-Catalog Sorting**: Configure sort rules independently for each catalog (Score, Release Date, Title, Progress, Date Added).
* **Drag-and-Drop Reordering**: Organize your catalogs in any sequence.
* **Enable or Disable Rows**: Toggle individual watchlists, single-tracker rows, recommendations, or discovery charts.
* **Per-Row Shape and Placement**: Give each row its own poster shape, or keep it out of Home and show it only in Discover.

---

### NSFW / Adult Content Filtering
An easy toggle in the dashboard to filter out 18+ and adult content across Discovery, Recommendations, Search, and Watchlists.

---

### Guest Mode (No Account Required)
You can install and use AniSync even without logging into any tracking account:
* Get full access to Discovery Catalogs, Airing Countdowns, Episode Filler Tags, Custom Poster Art, Title Languages, and NSFW filtering out of the box.

---

## 📥 Installation

1. Visit the **[AniSync Configuration Page](https://anisync.moe)**.
2. Sign in with **MyAnimeList**, **AniList**, **Simkl**, **Kitsu**, **Stremio**, or **Nuvio** (or continue as a Guest).
3. Choose your title language, metadata sources, poster style, and catalogs.
4. Click **Install** for Stremio or Nuvio, or copy the **Manifest URL** into your app.

---

## 🛠️ Self-Hosting

### 1. Environment Configuration

Copy `.env.example` to `.env` and fill it in. The main settings:

```env
# ── App ───────────────────────────────────────────────────────────────────
# Encrypts saved logins and API keys. Keep it safe and do not change it.
SECRET_KEY=generate_a_secure_random_string_here
FLASK_DEBUG=0
FLASK_RUN_HOST=yourdomain.com       # public hostname, no protocol
ADDON_LEGACY_HOSTS=                 # old hostnames that should still serve installs (comma-separated)

# ── MongoDB ───────────────────────────────────────────────────────────────
MONGO_URI=mongodb://mongo:27017
MONGO_DB=anisync

# ── Tracker OAuth Credentials ─────────────────────────────────────────────
# MyAnimeList (https://myanimelist.net/apiconfig) → redirect URI https://yourdomain.com/callback
MAL_CLIENT_ID=
MAL_CLIENT_SECRET=
# AniList (https://anilist.co/settings/developer) → redirect URI https://yourdomain.com/anilist-callback
ANILIST_CLIENT_ID=
ANILIST_CLIENT_SECRET=
# Simkl (https://simkl.com/settings/developer) → redirect URI https://yourdomain.com/simkl-callback
SIMKL_CLIENT_ID=
SIMKL_CLIENT_SECRET=
# Simkl Auth V2 (Simkl is retiring V1 tokens): create a V2 app with the same redirect URI
SIMKL_V2_CLIENT_ID=
SIMKL_V2_CLIENT_SECRET=
SIMKL_AUTH_V2_ENABLED=true

# ── Kitsu service account (Optional) ──────────────────────────────────────
# Unlocks age-restricted metadata when users turn off "Hide NSFW".
# Use a dedicated Kitsu account for the server, never a personal one.
KITSU_USERNAME=
KITSU_PASSWORD=

# ── Metadata & Artwork Keys (Optional) ────────────────────────────────────
TMDB_API_KEY=                       # streaming services, digital release dates
TMDB_READ_TOKEN=
ANIMESCHEDULE_TOKEN=                # exact episode release times, English dub schedule
TVDB_API_KEY=
FANART_API_KEY=

# ── Jikan (Optional, recommended) ─────────────────────────────────────────
# A self-hosted Jikan (https://github.com/jikan-me/jikan-rest) avoids public rate limits.
CUSTOM_JIKAN_URL=                   # e.g. http://jikan:8080/v4

# ── Proxy Support (Optional) ──────────────────────────────────────────────
# Route external API requests through an HTTP, HTTPS, or SOCKS5 proxy.
# Per-service overrides (PROXY_MAL, PROXY_ANILIST, PROXY_TMDB, ...) are listed in .env.example.
PROXY_URL=
```

Kitsu, Stremio, and Nuvio sign-ins need no developer app.

#### Keep SECRET_KEY safe

Use a long random key and back it up separately from MongoDB. Keep the same key across upgrades.
AniSync encrypts saved logins and API keys with it and stores a hash of each browser session ID.
If the key changes, AniSync doesn't start. Put the old key back.
If the log says SECRET_KEY doesn't match saved Stremio or Nuvio logins, fix the key and restart.
Until then, new tracker logins aren't encrypted.

Run these commands with the same database config and key as the app. Stop all workers before making changes.
Both repair commands show a preview unless you add `--yes`.
With Docker Compose: `docker compose stop app`, then `docker compose run --rm app python -m app.tools.tracker_logins check`.

- `python -m app.tools.tracker_logins check` checks the key and counts readable and unreadable values.
- `python -m app.tools.tracker_logins forget-unreadable` is for a lost key. With the new key, it removes
  unreadable tokens and API keys, drops unfinished account moves that need them, and resets the key check.
  Users must reconnect affected accounts and enter lost keys again.
- `python -m app.tools.tracker_logins prepare-downgrade` is needed **before going back to 2.0.6 or older**.
  It needs the original key, and users sign in again afterwards. For **2.0.7**, just change the image.

### 2. Docker Compose

```yaml
services:
  app:
    image: ghcr.io/atharvkharbade/anisync-addon:latest
    container_name: anisync
    mem_limit: 1g
    memswap_limit: 2g
    env_file:
      - .env
    environment:
      - MONGO_URI=mongodb://mongo:27017
    depends_on:
      mongo:
        condition: service_healthy
    healthcheck:
      test: ["CMD", "python3", "-c", "import urllib.request; urllib.request.urlopen('http://localhost:5000/health')"]
      interval: 30s
      timeout: 10s
      retries: 3
      start_period: 10s
    networks:
      - web-network
      - internal
    restart: unless-stopped

  mongo:
    image: mongo:7
    container_name: anisync-mongo
    mem_limit: 1g
    memswap_limit: 2g
    volumes:
      - mongo_data:/data/db
    healthcheck:
      test: ["CMD", "mongosh", "--eval", "db.adminCommand('ping')"]
      interval: 10s
      timeout: 5s
      retries: 5
    networks:
      - internal
    restart: unless-stopped

volumes:
  mongo_data:

networks:
  web-network:
    external: true
  internal:
    driver: bridge
```

---

## 🤝 Contributing

Contributions are welcome. Please read **[CONTRIBUTING.md](CONTRIBUTING.md)** before opening a pull request, and report security problems privately as described in **[SECURITY.md](SECURITY.md)**.

---

## ☕ Support the Project

If you enjoy using AniSync and would like to support its ongoing development and server hosting costs, consider [buying me a coffee on Ko-fi](https://ko-fi.com/atharvkharbade)! Any support is greatly appreciated.

---

## ⚠️ Disclaimer

**AniSync** is an open-source tool for synchronizing progress and displaying metadata from anime tracking services. It does not host, store, stream, or distribute any media or video content. Users are solely responsible for complying with the terms of service of any third-party services used in conjunction with AniSync.

---

## 📄 License

Distributed under the MIT License. See [LICENSE](LICENSE) for more information.

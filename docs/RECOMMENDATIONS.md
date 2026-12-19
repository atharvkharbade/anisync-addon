# Recommendation sources

AniSync rebuilds each user's recommendation rows in the background (about once a day, or after a settings save). This page says where the titles come from and what happens when a source is down.

## Sources

| Row | Main source | Backups |
|---|---|---|
| Because you watched | AniList recommendations for the seed show, read page by page until there are 15 unseen | MAL community recommendations, with the user's MAL token or AniSync's client ID, cached for everyone 7 days (`malv2:{id}`). If AniList fails: Jikan recommendations (`jikan:{id}`, 1 day), with details fetched for up to 10 unmapped titles |
| Theme rows | AniList search by genre + tag, paged until 30 titles pass the filters | Jikan `/anime` search with MAL genre/theme IDs (`mal_vocab.py`), only for themes whose tag has a MAL match |
| Top Picks, Inspired by your Favorites | Seed recommendations plus AniList discovery (genre, tag, studio, recent seasons) | Jikan search for genre, tag and season discovery; the shared popular pool (AniList, Jikan `/top/anime` if AniList fails) |

Gemini/DeepSeek only name theme rows, with the user's own key; they never supply titles.

## When rows change

- **Because you watched** rows keep their show for 20 hours, then take the next unused one the next time Stremio or Nuvio loads the addon. The row's ID and position stay the same; only its name and titles change.
- **Theme rows** keep their theme until it can no longer fill a row; rebuilds refresh the titles inside.
- **Refresh my rows** (Recommendations tab) asks for new shows and new themes now: it rebuilds, "Because you watched" rows rotate as soon as the rebuild is published, and each theme row gets a different theme (preferring a genre the other rows don't use; a row keeps its theme if no new one fills it). Once every 5 minutes.
- Saving a change to what rows are picked by (adult content, year range, popularity, hidden genres/tags/keywords, hiding shows on your lists, linked trackers) rotates both kinds of row the same way. Display settings (title language, sorting, AI ranking) only refresh the titles inside them.
- Save rebuilds only when a recommendation setting changed, recommendations were just turned on, or a theme row was added.

## Limits

- 8 AniList requests per rebuild for the basic lookups, plus 16 for extra pages, which stop 30 s before the rebuild's 90 s deadline. All of them share the per-minute AniList quota.
- 8 uncached MAL calls per rebuild; a 429 or server error stops MAL for the rest of that rebuild.
- 10 Jikan detail calls and 6 Jikan search pages per rebuild.

## When AniList is down

The rebuild carries on instead of being skipped:
- Feature lookups (genres, tags, relations) use what's cached (30 days, shared).
- Seed rows come from MAL, then Jikan. Titles only MAL/Jikan know are shown as *lite* titles: genres and tags from MAL's list, no relation data, so titles that read like a later season ("Season 2", "Part II", "Movie") are skipped.
- Theme rows and Top Picks discovery search Jikan and keep only titles with cached AniList features, so their filtering is unchanged.

Such a rebuild is stored as degraded and goes stale after 1 hour instead of 24, so the next one runs soon after AniList is back. The rebuild log line shows `degraded=<reasons>` (`features`, `anilist_seeds`, `discovery`, `themes`) and `lite_titles=N` in the row counts.

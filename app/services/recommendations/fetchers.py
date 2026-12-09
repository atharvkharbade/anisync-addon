
from app.api import anilist as anilist_api
from app.lib.log import get_logger
from app.services.http import get_client
from app.services.recommendations.shared_cache import cached_seed_rows, save_seed_rows
from config import Config

logger = get_logger("recs")


async def get_mal_recommendations_for_id(token: str | None, mal_id: str) -> list[dict]:
    key = f"mal:{mal_id}"
    cached = cached_seed_rows([key])
    if key in cached:
        return cached[key]
    items = []
    complete = False
    if token:
        client = get_client()
        url = f"{Config.MAL_API_URL}/anime/{mal_id}"
        params = {
            "fields": "recommendations{node{id,title,alternative_titles,main_picture,genres,start_season,media_type,popularity,mean,synopsis,average_episode_duration,status,num_episodes,nsfw}}"
        }
        headers = {"Authorization": f"Bearer {token}"}
        try:
            resp = await client.get(url, params=params, headers=headers, timeout=10, follow_redirects=True)
            if resp.status_code == 200:
                items = resp.json().get("recommendations", [])
                complete = True
        except Exception as e:
            logger.warning("Failed to fetch MAL recommendations for MAL ID %s: %s", mal_id, e)

    if not items and mal_id:
        try:
            from app.api.jikan import get_anime_recommendations

            jikan_recs = await get_anime_recommendations(mal_id)
            complete |= jikan_recs is not None
            if jikan_recs:
                for rec in jikan_recs:
                    entry = rec.get("entry", {})
                    mid = entry.get("mal_id")
                    title = entry.get("title") or entry.get("name")
                    url = entry.get("url") or ""
                    if not title and "/anime/" in url:
                        parts = url.split("/anime/")[1].split("/")
                        if len(parts) > 1:
                            title = parts[1].replace("_", " ")
                    if mid:
                        items.append({
                            "node": {
                                "id": mid,
                                "title": title or f"Anime #{mid}",
                            },
                            "num_recommendations": rec.get("votes", 0),
                        })
        except Exception as ex:
            logger.warning("Jikan recommendations fallback failed for MAL ID %s: %s", mal_id, ex)

    if complete:
        save_seed_rows({key: items})
    return items


async def get_anilist_recommendations_bulk(
    token: str | None, anilist_ids: list[int], *, by_seed: bool = False,
) -> list[dict] | dict[int, list[dict]]:
    rows = await get_anilist_seed_rows(token, anilist_ids)
    return rows if by_seed else [rec for recs in rows.values() for rec in recs]


async def get_anilist_seed_rows(token: str | None, anilist_ids: list[int]) -> dict[int, list[dict]]:
    ids = list(dict.fromkeys(int(aid) for aid in anilist_ids))
    cached = cached_seed_rows([f"anilist:{aid}" for aid in ids])
    missing = [aid for aid in ids if f"anilist:{aid}" not in cached]
    for start in range(0, len(missing), 8):
        fresh = await _fetch_anilist_seed_batch(token, missing[start:start + 8])
        by_key = {f"anilist:{aid}": items for aid, items in fresh.items()}
        save_seed_rows(by_key)
        cached.update(by_key)
    return {aid: cached[f"anilist:{aid}"] for aid in ids}


async def _fetch_anilist_seed_batch(token: str | None, anilist_ids: list[int]) -> dict[int, list[dict]]:
    rec_fields = """
          rating
          media {
            id
          }
          mediaRecommendation {
            id
            idMal
            status
            title {
              english
              romaji
              userPreferred
            }
            coverImage {
              large
              medium
            }
            bannerImage
            startDate {
              year
            }
            genres
            format
            duration
            episodes
            popularity
            averageScore
            description
          }
    """

    # Construct the query variables definition
    var_defs = ", ".join([f"$mediaId{i}: Int" for i in range(len(anilist_ids))])

    # Construct the query fields (aliases)
    alias_queries = []
    for i in range(len(anilist_ids)):
        alias_queries.append(f"""
      page_{i}: Page(page: 1, perPage: 15) {{
        recommendations(mediaId: $mediaId{i}, sort: RATING_DESC) {{
          {rec_fields}
        }}
      }}
        """)

    query = f"""
    query ({var_defs}) {{
      {"".join(alias_queries)}
    }}
    """

    variables = {f"mediaId{i}": aid for i, aid in enumerate(anilist_ids)}

    res = await anilist_api._gql(token, query, variables)
    data = res.get("data") or {}
    rows = {}
    for index, aid in enumerate(anilist_ids):
        page = data.get(f"page_{index}") or {}
        items = page.get("recommendations")
        if not isinstance(items, list):
            raise anilist_api.AnilistRecommendationDeferred("Incomplete AniList recommendations response")
        rows[aid] = items
    if res.get("errors"):
        raise anilist_api.AnilistRecommendationDeferred("AniList recommendation query returned errors")
    return rows

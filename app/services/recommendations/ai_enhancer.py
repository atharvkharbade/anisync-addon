import json

from app.lib.log import get_logger
from app.services.http import get_client
from config import Config

logger = get_logger("recs")


def _build_prompt(
    sorted_user_history: list[dict],
    candidate_lists: dict[str, list[dict]],
) -> tuple[str, dict[str, dict]]:
    """Builds user watch history and candidate anime prompt for AI recommendation models."""
    candidates_by_id = {}
    for item_list in candidate_lists.values():
        for item in item_list[:8]:
            if item.get("id") and item.get("name"):
                candidates_by_id.setdefault(str(item["id"]), item)

    if not candidates_by_id:
        return "", {}

    history_lines = []
    for show in sorted_user_history[:15]:
        status = show["status"].lower() if show.get("status") else "watched"
        rating_str = f"rated {show['rating']}/10" if show.get("rating") else "no rating"
        history_lines.append(f"- {show.get('title', 'Unknown')} ({status}, {rating_str})")
    history_text = "\n".join(history_lines)
    candidates_text = "\n".join([f"- {item_id}: {item['name']}" for item_id, item in candidates_by_id.items()])

    prompt = f"""
    You are an advanced anime recommendation assistant.
    Based on the user's anime watch history:
    {history_text}

    And this list of candidate anime recommendations:
    {candidates_text}

    Select the relevant candidates. Return a JSON object with a "promote" array of exact candidate IDs.
    Return only the JSON object.
    """
    return prompt.strip(), candidates_by_id


def _apply_promotions(candidate_lists: dict[str, list[dict]], response: dict) -> dict[str, list[dict]]:
    promoted = response.get("promote") if isinstance(response, dict) else None
    if not isinstance(promoted, list):
        return candidate_lists
    ids = {candidate for candidate in promoted if isinstance(candidate, str)}
    return {
        name: sorted(items, key=lambda item: str(item.get("id")) not in ids)
        for name, items in candidate_lists.items()
    }


async def enhance_recommendations_with_gemini(
    gemini_api_key: str,
    sorted_user_history: list[dict],
    candidate_lists: dict[str, list[dict]],
) -> dict[str, list[dict]]:
    """
    Enhance recommendation lists using Google Gemini API with fallback models.
    Passes API key securely via x-goog-api-key header to eliminate cleartext URL logging.
    Prioritizes fast free-tier lite models first for sub-second generation.
    """
    if not gemini_api_key or not gemini_api_key.strip():
        return candidate_lists

    prompt, candidates_by_id = _build_prompt(sorted_user_history, candidate_lists)
    if not prompt or not candidates_by_id:
        return candidate_lists

    try:
        models = [
            "gemini-3.5-flash-lite",
            "gemini-3.1-flash-lite",
            "gemini-3.6-flash",
            "gemini-3.5-flash",
            "gemini-2.5-flash",
            "gemini-3.8-flash",
            "gemini-3.7-flash",
        ]
        payload = {
            "contents": [{"parts": [{"text": prompt}]}],
            "generationConfig": {"responseMimeType": "application/json"},
        }
        headers = {
            "x-goog-api-key": gemini_api_key.strip(),
            "Content-Type": "application/json",
        }
        client = get_client()
        resp = None
        for model in models:
            try:
                url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"
                r = await client.post(url, json=payload, headers=headers, timeout=15.0)
                if r.status_code == 200:
                    resp = r
                    logger.debug("Successfully generated AI recommendations via Gemini model %s", model)
                    break
                else:
                    logger.warning(
                        "Gemini model %s returned status %s, attempting next fallback model...",
                        model,
                        r.status_code,
                    )
            except Exception as model_err:
                logger.warning("Gemini model %s failed (%s), attempting next fallback model...", model, model_err)

        if resp and resp.status_code == 200:
            res_json = resp.json()
            text = res_json["candidates"][0]["content"]["parts"][0]["text"]
            promotions = json.loads(text)
            return _apply_promotions(candidate_lists, promotions)
        elif resp:
            logger.warning("Gemini API call failed with status %s", resp.status_code)
    except Exception as e:
        logger.warning("Failed to enhance recommendations with Gemini: %s", e)

    return candidate_lists


async def enhance_recommendations_with_deepseek(
    deepseek_api_key: str,
    sorted_user_history: list[dict],
    candidate_lists: dict[str, list[dict]],
) -> dict[str, list[dict]]:
    """
    Enhance recommendation lists using DeepSeek official API (deepseek-chat).
    Passes API key securely via Authorization: Bearer header.
    Returns candidate lists with relevant titles promoted.
    """
    if not deepseek_api_key or not deepseek_api_key.strip():
        return candidate_lists

    prompt, candidates_by_id = _build_prompt(sorted_user_history, candidate_lists)
    if not prompt or not candidates_by_id:
        return candidate_lists

    try:
        url = "https://api.deepseek.com/chat/completions"
        headers = {
            "Authorization": f"Bearer {deepseek_api_key.strip()}",
            "Content-Type": "application/json",
        }
        payload = {
            "model": Config.DEEPSEEK_MODEL,
            "messages": [
                {
                    "role": "system",
                    "content": "You are an advanced anime recommendation assistant that outputs raw JSON.",
                },
                {
                    "role": "user",
                    "content": prompt,
                },
            ],
            "response_format": {"type": "json_object"},
            "max_tokens": 3000,
        }
        client = get_client()
        resp = await client.post(url, json=payload, headers=headers, timeout=30.0)

        if resp.status_code == 200:
            res_json = resp.json()
            content = res_json["choices"][0]["message"]["content"]
            promotions = json.loads(content)
            logger.debug("Successfully generated AI recommendations via DeepSeek %s", Config.DEEPSEEK_MODEL)
            return _apply_promotions(candidate_lists, promotions)
        else:
            logger.warning("DeepSeek API call failed with status %s", resp.status_code)
    except Exception as e:
        logger.warning("Failed to enhance recommendations with DeepSeek: %s", e)

    return candidate_lists

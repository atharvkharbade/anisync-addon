import json

from app.lib.log import get_logger
from app.services.http import get_client
from config import Config

logger = get_logger("recs")

# Tried in order. Lite models answer in about a second on Google's free tier; the full Flash
# models routinely run past our timeouts there, so they are left out. "gemini-flash-lite-latest"
# is Google's alias for the newest Lite model and keeps the list working as models retire.
GEMINI_MODELS = (
    "gemini-3.5-flash-lite",
    "gemini-3.1-flash-lite",
    "gemini-2.5-flash",
    "gemini-flash-lite-latest",
)


async def _post_gemini_json(api_key: str, model: str, prompt: str):
    return await get_client().post(
        f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent",
        json={
            "contents": [{"parts": [{"text": prompt}]}],
            "generationConfig": {"responseMimeType": "application/json"},
        },
        headers={"x-goog-api-key": api_key.strip(), "Content-Type": "application/json"},
        timeout=15.0,
    )


async def _post_deepseek_json(api_key: str, prompt: str, instructions: str):
    return await get_client().post(
        "https://api.deepseek.com/chat/completions",
        json={
            "model": Config.DEEPSEEK_MODEL,
            "messages": [{"role": "system", "content": instructions}, {"role": "user", "content": prompt}],
            "response_format": {"type": "json_object"},
            "max_tokens": 3000,
            # deepseek-flash reasons first by default; ranking a list doesn't need it.
            "thinking": {"type": "disabled"},
        },
        headers={"Authorization": f"Bearer {api_key.strip()}", "Content-Type": "application/json"},
        timeout=30.0,
    )


async def _post_gemini_with_fallback(api_key: str, prompt: str):
    """First successful response across GEMINI_MODELS, else the last failure (or None)."""
    response = None
    for model in GEMINI_MODELS:
        try:
            response = await _post_gemini_json(api_key, model, prompt)
        except Exception as error:
            logger.warning("Gemini model %s failed (%s), trying the next model", model, type(error).__name__)
            continue
        if response.status_code == 200:
            logger.debug("Gemini answered with %s", model)
            return response
        logger.warning("Gemini model %s returned HTTP %s, trying the next model", model, response.status_code)
        if response.status_code in (400, 401, 403):
            break  # Bad key or request: other models won't do better.
    return response


def _gemini_json(response):
    return json.loads(response.json()["candidates"][0]["content"]["parts"][0]["text"])


def _deepseek_json(response):
    return json.loads(response.json()["choices"][0]["message"]["content"])


async def request_theme_design(user: dict, prompt: str) -> dict | None:
    gemini_key = (user.get("gemini_api_key") or "").strip()
    deepseek_key = (user.get("deepseek_api_key") or "").strip()
    if not user.get("enable_ai_recommendations", bool(gemini_key or deepseek_key)):
        return None
    try:
        if (user.get("ai_provider") or "gemini").lower() == "deepseek" and deepseek_key:
            response = await _post_deepseek_json(deepseek_key, prompt, "Return the requested JSON object.")
            decode = _deepseek_json
        elif gemini_key:
            response = await _post_gemini_with_fallback(gemini_key, prompt)
            decode = _gemini_json
        else:
            return None
        if response is not None and response.status_code == 200:
            data = decode(response)
            return data if isinstance(data, dict) else None
        logger.warning("Theme design provider returned HTTP %s", getattr(response, "status_code", "none"))
    except Exception as error:
        logger.warning("Theme design provider failed: %s", type(error).__name__)
    return None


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
        resp = await _post_gemini_with_fallback(gemini_api_key, prompt)
        if resp is not None and resp.status_code == 200:
            return _apply_promotions(candidate_lists, _gemini_json(resp))
        if resp is not None:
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
    Enhance recommendation lists using DeepSeek's official API (Config.DEEPSEEK_MODEL).
    Passes API key securely via Authorization: Bearer header.
    Returns candidate lists with relevant titles promoted.
    """
    if not deepseek_api_key or not deepseek_api_key.strip():
        return candidate_lists

    prompt, candidates_by_id = _build_prompt(sorted_user_history, candidate_lists)
    if not prompt or not candidates_by_id:
        return candidate_lists

    try:
        resp = await _post_deepseek_json(
            deepseek_api_key, prompt, "You are an advanced anime recommendation assistant that outputs raw JSON.",
        )

        if resp.status_code == 200:
            logger.debug("Successfully generated AI recommendations via DeepSeek %s", Config.DEEPSEEK_MODEL)
            return _apply_promotions(candidate_lists, _deepseek_json(resp))
        else:
            logger.warning("DeepSeek API call failed with status %s", resp.status_code)
    except Exception as e:
        logger.warning("Failed to enhance recommendations with DeepSeek: %s", e)

    return candidate_lists

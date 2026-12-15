import asyncio

from quart import request

from app.lib.art_patterns import is_safe_poster_key
from app.routes.utils import rate_limit

from .blueprint import ui_bp


def _extract_api_key(data) -> str | None:
    if not isinstance(data, dict):
        return None
    raw = data.get("api_key")
    if not isinstance(raw, str):
        return None
    return raw.strip() or None


async def check_gemini_api_key_valid(api_key: str) -> tuple[bool, str]:
    import httpx

    if not api_key:
        return False, "Key cannot be empty"

    from app.services.recommendations.ai_enhancer import GEMINI_MODELS as models

    payload = {"contents": [{"parts": [{"text": "Hello, respond with OK if you read this."}]}]}
    last_error = "Invalid API key"

    clean_key = api_key.strip()
    headers = {"x-goog-api-key": clean_key}

    async with httpx.AsyncClient(timeout=10) as client:
        for model in models:
            try:
                url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"
                resp = await client.post(url, json=payload, headers=headers)
                if resp.status_code == 200:
                    return True, "API key verified"

                err_data = {}
                try:
                    err_data = resp.json().get("error", {})
                    last_error = err_data.get("message", "Invalid API key")
                except Exception:
                    last_error = f"HTTP {resp.status_code}"

                # Early-exit if the API key is fundamentally invalid to avoid cascading through all fallback models
                error_details = err_data.get("details", [])
                if any(isinstance(d, dict) and d.get("reason") == "API_KEY_INVALID" for d in error_details):
                    return False, last_error
                if resp.status_code in (400, 403) and ("API key" in last_error or "API_KEY" in str(err_data)):
                    return False, last_error
            except Exception as e:
                last_error = f"Validation failed: {str(e)}"

    return False, last_error


async def check_deepseek_api_key_valid(api_key: str) -> tuple[bool, str]:
    if not api_key or not api_key.strip():
        return False, "Key cannot be empty"

    import httpx
    clean_key = api_key.strip()
    try:
        headers = {"Authorization": f"Bearer {clean_key}"}
        url = "https://api.deepseek.com/models"
        async with httpx.AsyncClient(timeout=6.0) as client:
            resp = await client.get(url, headers=headers)
            if resp.status_code == 200:
                return True, "API key verified ✓"

            try:
                err_msg = resp.json().get("error", {}).get("message", "Invalid DeepSeek API key")
            except Exception:
                err_msg = f"HTTP {resp.status_code}"
            return False, err_msg
    except Exception as e:
        return False, f"Validation failed: {str(e)}"


@ui_bp.route("/gemini/validation", methods=["POST"])
@rate_limit(limit=10, period_seconds=60)
async def validate_gemini_key():
    data = await request.get_json(silent=True)
    api_key = _extract_api_key(data)
    if not api_key:
        return {"status": "error", "message": "Key cannot be empty"}, 400
    is_valid, msg = await check_gemini_api_key_valid(api_key)
    if is_valid:
        return {"status": "success", "message": msg}
    return {"status": "error", "message": msg}, 400


@ui_bp.route("/deepseek/validation", methods=["POST"])
@rate_limit(limit=10, period_seconds=60)
async def validate_deepseek_key():
    data = await request.get_json(silent=True)
    api_key = _extract_api_key(data)
    if not api_key:
        return {"status": "error", "message": "Key cannot be empty"}, 400
    is_valid, msg = await check_deepseek_api_key_valid(api_key)
    if is_valid:
        return {"status": "success", "message": msg}
    return {"status": "error", "message": msg}, 400


@ui_bp.route("/rpdb/validation", methods=["POST"])
@rate_limit(limit=10, period_seconds=60)
async def validate_rpdb_key():
    data = await request.get_json(silent=True)
    api_key = _extract_api_key(data)
    if not api_key:
        return {"status": "error", "message": "Key cannot be empty"}, 400
    if not is_safe_poster_key(api_key):
        return {"status": "error", "message": "Invalid RPDB API key"}, 400
    try:
        from app.services.poster import validate_rpdb_api_key

        is_valid = await validate_rpdb_api_key(api_key)
        if is_valid:
            return {"status": "success", "message": "API key verified ✓"}
        else:
            return {"status": "error", "message": "Invalid RPDB API key"}, 400
    except Exception as e:
        return {"status": "error", "message": f"Validation failed: {str(e)}"}, 500


@ui_bp.route("/top_poster/validation", methods=["POST"])
@rate_limit(limit=10, period_seconds=60)
async def validate_top_poster_key():
    data = await request.get_json(silent=True)
    api_key = _extract_api_key(data)
    if not api_key:
        return {"status": "error", "message": "Key cannot be empty"}, 400
    if not is_safe_poster_key(api_key):
        return {"status": "error", "message": "Invalid TOP Posters API key"}, 400
    try:
        from app.services.poster import validate_top_poster_api_key

        is_valid = await validate_top_poster_api_key(api_key)
        if is_valid:
            return {"status": "success", "message": "API key verified ✓"}
        else:
            return {"status": "error", "message": "Invalid TOP Posters API key"}, 400
    except Exception as e:
        return {"status": "error", "message": f"Validation failed: {str(e)}"}, 500


async def check_fanart_api_key_valid(api_key: str) -> tuple[bool, str]:
    if not api_key or not api_key.strip():
        return False, "Key cannot be empty"

    clean_key = api_key.strip()
    try:
        from app.services.http import get_client
        from config import Config
        client = get_client()

        # Test as api-key directly
        resp = await client.get("https://webservice.fanart.tv/v3/tv/267440", headers={"api-key": clean_key}, timeout=5.0)
        if resp.status_code == 200:
            return True, "API key verified ✓"

        # If 401 and server key is present, test as client-key
        if Config.FANART_API_KEY:
            resp2 = await client.get(
                "https://webservice.fanart.tv/v3/tv/267440",
                headers={"api-key": Config.FANART_API_KEY, "client-key": clean_key},
                timeout=5.0,
            )
            if resp2.status_code == 200:
                return True, "API key verified ✓"

        return False, "Invalid Fanart.tv API key"
    except Exception as e:
        return False, f"Validation failed: {str(e)}"


@ui_bp.route("/fanart/validation", methods=["POST"])
@rate_limit(limit=10, period_seconds=60)
async def validate_fanart_key():
    data = await request.get_json(silent=True)
    api_key = _extract_api_key(data)
    if not api_key:
        return {"status": "error", "message": "Key cannot be empty"}, 400
    is_valid, msg = await check_fanart_api_key_valid(api_key)
    if is_valid:
        return {"status": "success", "message": msg}
    return {"status": "error", "message": msg}, 400


@ui_bp.route("/health")
@rate_limit(limit=60, period_seconds=60)
async def health():
    from app.services.db import db

    try:
        # Verify MongoDB is reachable
        await asyncio.to_thread(db.command, "ping")
        return {"status": "healthy", "database": "connected"}, 200
    except Exception as e:
        return {"status": "unhealthy", "database": str(e)}, 500

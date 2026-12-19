"""MDBList API client for imported anime catalogs.

All requests go exclusively to https://api.mdblist.com. User input is parsed into
a numeric list ID or (user, list) slug; arbitrary user-supplied URLs are never fetched.
"""

import asyncio
import re
from urllib.parse import quote, urlsplit

import httpx

from app.services.http import get_client

MDBLIST_API_BASE = "https://api.mdblist.com"
TIMEOUT = 10.0
MAX_ITEMS = 1000
PAGE_SIZE = 200

_SLUG_RE = re.compile(r"^[A-Za-z0-9._-]{1,80}$")
_NUM_RE = re.compile(r"^[0-9]{1,12}$")


class MdbListError(Exception):
    def __init__(self, message: str, *, status: int | None = None, rate_limited: bool = False):
        super().__init__(message)
        self.status = status
        self.rate_limited = rate_limited


def _valid_slug(value: str) -> bool:
    return value not in (".", "..") and _SLUG_RE.fullmatch(value) is not None


def parse_mdblist_input(raw: str) -> dict:
    """Parse an MDBList URL, 'user/listname' slug, or numeric list ID.

    Returns either {'list_id': '<digits>'} or {'user': '<user>', 'list': '<list>'}.
    Raises ValueError on invalid input.
    """
    text = str(raw or "").strip()
    if not text:
        raise ValueError("Enter an MDBList URL, user/list slug, or numeric list ID.")

    if _NUM_RE.match(text):
        return {"list_id": text}

    if text.startswith(("http://", "https://")):
        parts = urlsplit(text)
        host = (parts.hostname or "").lower()
        if host not in ("mdblist.com", "www.mdblist.com", "api.mdblist.com"):
            raise ValueError("Only mdblist.com list URLs are supported.")
        segments = [seg for seg in parts.path.split("/") if seg]
        if len(segments) >= 3 and segments[0].lower() == "lists":
            user_seg, list_seg = segments[1], segments[2]
            if _valid_slug(user_seg) and _valid_slug(list_seg):
                return {"user": user_seg, "list": list_seg}
        if len(segments) >= 2 and segments[0].lower() == "lists" and _NUM_RE.match(segments[1]):
            return {"list_id": segments[1]}
        raise ValueError("Could not read a list from that MDBList URL.")

    cleaned = text.strip("/")
    if cleaned.startswith("lists/"):
        cleaned = cleaned[len("lists/") :]
    if _NUM_RE.match(cleaned):
        return {"list_id": cleaned}
    if "/" in cleaned:
        parts = [p for p in cleaned.split("/") if p]
        if len(parts) == 2 and _valid_slug(parts[0]) and _valid_slug(parts[1]):
            return {"user": parts[0], "list": parts[1]}
    raise ValueError("Enter a valid MDBList URL, user/listname, or numeric list ID.")


async def fetch_mdblist_items(api_key: str, parsed: dict) -> tuple[list[dict], int]:
    """Fetch up to 1000 items within 10 seconds, using the server's total when available."""
    key = str(api_key or "").strip()
    if not key:
        raise MdbListError("An MDBList API key is required.", status=401)

    if "list_id" in parsed:
        list_id = str(parsed["list_id"])
        if not _NUM_RE.match(list_id):
            raise MdbListError("Invalid MDBList ID.", status=400)
        url = f"{MDBLIST_API_BASE}/lists/{list_id}/items"
    elif "user" in parsed and "list" in parsed:
        user_seg = str(parsed["user"])
        list_seg = str(parsed["list"])
        if not (_valid_slug(user_seg) and _valid_slug(list_seg)):
            raise MdbListError("Invalid MDBList user/list.", status=400)
        url = f"{MDBLIST_API_BASE}/lists/{quote(user_seg, safe='')}/{quote(list_seg, safe='')}/items"
    else:
        raise MdbListError("Invalid MDBList target.", status=400)

    items = []
    total = None
    try:
        async with asyncio.timeout(TIMEOUT):
            for offset in range(0, MAX_ITEMS, PAGE_SIZE):
                response = await get_client().get(
                    url,
                    params={
                        "apikey": key, "limit": PAGE_SIZE, "offset": offset,
                        "unified": "true", "append_to_response": "poster",
                    },
                    timeout=TIMEOUT, follow_redirects=False,
                )
                page = _decode_page(response)
                items.extend(page)
                reported = response.headers.get("X-Total-Items", "")
                if re.fullmatch(r"[0-9]{1,12}", reported):
                    total = int(reported)
                more = response.headers.get("X-Has-More", "").lower()
                if not page or more == "false" or (more != "true" and (
                    len(page) < PAGE_SIZE or (total is not None and len(items) >= total)
                )):
                    break
    except (TimeoutError, httpx.TimeoutException):
        raise MdbListError("MDBList request timed out.", status=504) from None
    except httpx.RequestError:
        raise MdbListError("Could not reach MDBList.") from None
    return items[:MAX_ITEMS], total if total is not None else len(items[:MAX_ITEMS])


def _decode_page(resp: httpx.Response) -> list[dict]:
    if resp.status_code == 429:
        raise MdbListError("MDBList rate limit reached. Try again later.", status=429, rate_limited=True)
    if resp.status_code in (401, 403):
        raise MdbListError("MDBList API key was rejected or the list is private.", status=resp.status_code)
    if resp.status_code == 404:
        raise MdbListError("MDBList list was not found.", status=404)
    if not 200 <= resp.status_code < 300:
        raise MdbListError(f"MDBList returned HTTP {resp.status_code}.", status=resp.status_code)

    try:
        payload = resp.json()
    except ValueError:
        raise MdbListError("MDBList returned invalid JSON.") from None

    if isinstance(payload, list):
        return [item for item in payload if isinstance(item, dict)]
    if isinstance(payload, dict):
        buckets = [payload[name] for name in ("movies", "shows", "items") if isinstance(payload.get(name), list)]
        if buckets:
            items = [item for bucket in buckets for item in bucket if isinstance(item, dict)]
            if all(type(item.get("rank")) is int for item in items):
                items.sort(key=lambda item: item["rank"])
            return items
    raise MdbListError("MDBList returned invalid JSON.")

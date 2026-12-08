from __future__ import annotations

import httpx

from tools.cache import get_cached, set_cached
from tools.http_utils import parse_json_response


NOMINATIM_URL = "https://nominatim.openstreetmap.org/search"
USER_AGENT = "RouteGuard/1.0"


async def geocode_location(query: str) -> dict[str, str | float]:
    normalized_query = query.strip()
    if not normalized_query:
        return {
            "error": "A location query is required.",
            "hint": "Enter a place name or address and try again.",
        }

    cache_key = ("geocode", normalized_query.casefold())
    cached = get_cached(cache_key)
    if cached is not None:
        return cached

    try:
        async with httpx.AsyncClient(timeout=20) as client:
            response = await client.get(
                NOMINATIM_URL,
                params={"q": normalized_query, "format": "jsonv2", "limit": 1},
                headers={"User-Agent": USER_AGENT},
            )
            results = parse_json_response(response, "Nominatim")
    except httpx.HTTPError:
        return {
            "error": "The geocoding service could not be reached.",
            "hint": "Try again later or check the location query.",
        }

    except RuntimeError as exc:
        return {
            "error": str(exc),
            "hint": "Try again later or check the location query.",
        }

    if not isinstance(results, list) or not results or not isinstance(results[0], dict):
        return {
            "error": "No matching location was found.",
            "hint": "Try a more specific place name or address.",
        }

    result = results[0]
    result = {
        "lat": float(result["lat"]),
        "lon": float(result["lon"]),
        "display_name": result["display_name"],
    }
    set_cached(cache_key, result)
    return result

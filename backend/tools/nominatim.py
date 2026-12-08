from __future__ import annotations

import asyncio
import math
import os
import re
from collections.abc import Mapping
from difflib import SequenceMatcher
from urllib.parse import quote

import httpx

from tools.cache import get_cached, set_cached
from tools.http_utils import parse_json_response


NOMINATIM_URL = "https://nominatim.openstreetmap.org/search"
TOMTOM_SEARCH_URL = "https://api.tomtom.com/search/2/search"
TOMTOM_CLIENT_TIMEOUT_SECONDS = 8.0
USER_AGENT = "RouteGuard/1.0"


def _query_variants(query: str) -> list[str]:
    parts = [part.strip() for part in query.split(",") if part.strip()]
    variants: list[str] = []
    while parts:
        variants.append(", ".join(parts))
        if len(parts) == 1:
            break
        parts = parts[1:]
    return variants


def _query_token_weights(query: str) -> dict[str, int]:
    parts = [part.strip() for part in query.split(",") if part.strip()]
    if not parts:
        parts = [query]
    weights: dict[str, int] = {}
    for index, part in enumerate(parts):
        weight = 1 if len(parts) == 1 or index == 0 else 3
        for token in re.findall(r"[^\W_]+", part.casefold(), flags=re.UNICODE):
            weights[token] = max(weights.get(token, 0), weight)
    return weights


def _token_matches(token: str, candidates: set[str]) -> bool:
    if token in candidates:
        return True
    return len(token) >= 5 and any(
        SequenceMatcher(None, token, candidate).ratio() >= 0.82
        for candidate in candidates
        if len(candidate) >= 5
    )


def _location_score(result: Mapping[str, object], query: str) -> int:
    address = result.get("address")
    address = address if isinstance(address, Mapping) else {}
    poi = result.get("poi")
    poi = poi if isinstance(poi, Mapping) else {}
    address_values = [
        address.get("freeformAddress"),
        address.get("localName"),
        address.get("municipality"),
        address.get("municipalitySubdivision"),
        address.get("countrySecondarySubdivision"),
        address.get("countrySubdivision"),
        address.get("countrySubdivisionCode"),
        address.get("country"),
        address.get("countryCode"),
        address.get("countryCodeISO3"),
        address.get("country_code"),
        result.get("display_name"),
    ]
    address_tokens = {
        token
        for value in address_values
        if isinstance(value, str)
        for token in re.findall(r"[^\W_]+", value.casefold(), flags=re.UNICODE)
    }
    result_tokens = set(address_tokens)
    for value in (poi.get("name"), result.get("name")):
        if isinstance(value, str):
            result_tokens.update(
                re.findall(r"[^\W_]+", value.casefold(), flags=re.UNICODE)
            )
    query_parts = [part.strip() for part in query.split(",") if part.strip()]
    location_match_tokens = (
        result_tokens if len(query_parts) == 1 else address_tokens
    )
    location_hints = []
    if len(query_parts) > 1:
        location_hints.append(query_parts[-1])
        if len(query_parts) > 2:
            location_hints.append(" ".join(query_parts[1:-1]))
    elif query_parts:
        location_hints.append(query_parts[0])
    for hint in location_hints:
        hint_tokens = re.findall(r"[^\W_]+", hint.casefold(), flags=re.UNICODE)
        if hint_tokens and not any(
            _token_matches(token, location_match_tokens)
            for token in hint_tokens
        ):
            return -1
    return sum(
        weight
        for token, weight in _query_token_weights(query).items()
        if _token_matches(token, result_tokens)
    )


def _tomtom_location(
    results: object,
    query: str,
) -> dict[str, str | float] | None:
    if not isinstance(results, list):
        return None
    candidates: list[tuple[int, dict[str, str | float]]] = []
    for result in results:
        if not isinstance(result, Mapping):
            continue
        position = result.get("position")
        if not isinstance(position, Mapping):
            continue
        try:
            lat = float(position["lat"])
            lon = float(position["lon"])
        except (KeyError, TypeError, ValueError):
            continue
        if (
            not math.isfinite(lat)
            or not math.isfinite(lon)
            or not -90 <= lat <= 90
            or not -180 <= lon <= 180
        ):
            continue
        poi = result.get("poi")
        poi = poi if isinstance(poi, Mapping) else {}
        address = result.get("address")
        address = address if isinstance(address, Mapping) else {}
        display_name = (
            poi.get("name")
            or address.get("freeformAddress")
            or address.get("municipality")
            or query
        )
        candidates.append(
            (
                _location_score(result, query),
                {
                    "lat": lat,
                    "lon": lon,
                    "display_name": str(display_name),
                },
            )
        )
    if not candidates:
        return None
    best_score = max(score for score, _ in candidates)
    if best_score < 0:
        return None
    return next(
        location
        for score, location in candidates
        if score == best_score
    )


def _nominatim_location(
    results: object,
    query: str,
) -> dict[str, str | float] | None:
    if not isinstance(results, list):
        return None
    candidates: list[tuple[int, dict[str, str | float]]] = []
    for result in results:
        if not isinstance(result, Mapping):
            continue
        try:
            lat = float(result["lat"])
            lon = float(result["lon"])
        except (KeyError, TypeError, ValueError):
            continue
        if (
            not math.isfinite(lat)
            or not math.isfinite(lon)
            or not -90 <= lat <= 90
            or not -180 <= lon <= 180
        ):
            continue
        display_name = result.get("display_name")
        if not isinstance(display_name, str) or not display_name.strip():
            continue
        candidates.append(
            (
                _location_score(result, query),
                {
                    "lat": lat,
                    "lon": lon,
                    "display_name": display_name,
                },
            )
        )
    if not candidates:
        return None
    best_score = max(score for score, _ in candidates)
    if best_score < 0:
        return None
    return next(
        location
        for score, location in candidates
        if score == best_score
    )


async def _geocode_tomtom(
    search_query: str,
    origin_query: str,
    api_key: str,
) -> dict[str, str | float] | None:
    url = f"{TOMTOM_SEARCH_URL}/{quote(search_query, safe='')}.json"
    try:
        async with httpx.AsyncClient(
            timeout=TOMTOM_CLIENT_TIMEOUT_SECONDS
        ) as client:
            response = await client.get(
                url,
                params={
                    "key": api_key,
                    "limit": 5,
                    "typeahead": "false",
                },
            )
            payload = parse_json_response(response, "TomTom")
    except (httpx.HTTPError, asyncio.TimeoutError, RuntimeError):
        return None
    if not isinstance(payload, Mapping):
        return None
    return _tomtom_location(payload.get("results"), origin_query)


async def geocode_location(query: str) -> dict[str, str | float]:
    normalized_query = query.strip()
    if not normalized_query:
        return {
            "error": "A location query is required.",
            "hint": "Enter a place name or address and try again.",
        }

    api_key = os.getenv("TOMTOM_API_KEY", "").strip()
    cache_key = (
        "geocode",
        "origin-v2",
        normalized_query.casefold(),
        bool(api_key),
    )
    cached = get_cached(cache_key)
    if cached is not None:
        return cached

    query_variants = _query_variants(normalized_query)
    if api_key:
        for search_query in query_variants:
            tomtom_result = await _geocode_tomtom(
                search_query,
                normalized_query,
                api_key,
            )
            if tomtom_result is not None:
                set_cached(cache_key, tomtom_result)
                return tomtom_result

    for search_query in query_variants:
        try:
            async with httpx.AsyncClient(timeout=20) as client:
                response = await client.get(
                    NOMINATIM_URL,
                    params={
                        "q": search_query,
                        "format": "jsonv2",
                        "limit": 5,
                    },
                    headers={"User-Agent": USER_AGENT},
                )
                results = parse_json_response(response, "Nominatim")
        except (httpx.HTTPError, asyncio.TimeoutError, RuntimeError):
            continue
        result = _nominatim_location(results, normalized_query)
        if result is not None:
            set_cached(cache_key, result)
            return result

    raise ValueError("Could not locate starting address")

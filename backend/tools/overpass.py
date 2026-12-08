from __future__ import annotations

import asyncio
import math
import re
from collections.abc import Mapping, Sequence
from datetime import time
from typing import Any

import httpx

from tools.cache import get_cached, set_cached
from tools.http_utils import parse_json_response
from tools.nominatim import NOMINATIM_URL, USER_AGENT


OVERPASS_URL = "https://overpass-api.de/api/interpreter"
OVERPASS_FALLBACK_URLS = (
    "https://overpass.kumi.systems/api/interpreter",
    "https://maps.mail.ru/osm/tools/overpass/api/interpreter",
)
OVERPASS_ENDPOINTS = (OVERPASS_URL, *OVERPASS_FALLBACK_URLS)
OVERPASS_CLIENT_TIMEOUT_SECONDS = 6.0
OVERPASS_PRIMARY_BUDGET_SECONDS = 1.5
OVERPASS_FALLBACK_BUDGET_SECONDS = 1.5

HOURS_PATTERN = re.compile(r"(?<!\d)(\d{1,2}:\d{2})\s*-\s*(\d{1,2}:\d{2})")
TAG_KEY_PATTERN = re.compile(r"^[\w:.-]{1,80}$", re.UNICODE)
TAG_VALUE_PATTERN = re.compile(r"^[\w .:/+'()-]{1,100}$", re.UNICODE)


def _coordinates(element: Mapping[str, Any]) -> tuple[float, float] | None:
    if "lat" in element and "lon" in element:
        return float(element["lat"]), float(element["lon"])

    center = element.get("center")
    if isinstance(center, Mapping) and "lat" in center and "lon" in center:
        return float(center["lat"]), float(center["lon"])
    return None


def _distance_meters(
    origin_lat: float,
    origin_lon: float,
    target_lat: float,
    target_lon: float,
) -> float:
    earth_radius_m = 6_371_000
    origin_lat_radians = math.radians(origin_lat)
    target_lat_radians = math.radians(target_lat)
    latitude_delta = target_lat_radians - origin_lat_radians
    longitude_delta = math.radians(target_lon - origin_lon)
    haversine = (
        math.sin(latitude_delta / 2) ** 2
        + math.cos(origin_lat_radians)
        * math.cos(target_lat_radians)
        * math.sin(longitude_delta / 2) ** 2
    )
    return earth_radius_m * 2 * math.asin(math.sqrt(haversine))


def _opening_times(
    opening_hours: str | None,
) -> tuple[str, str]:
    if opening_hours:
        normalized_hours = opening_hours.strip().lower()
        if normalized_hours == "24/7":
            return "00:00", "22:00"
        if normalized_hours in {"off", "closed"}:
            return "00:00", "00:00"

        matches = list(HOURS_PATTERN.finditer(opening_hours))
        if matches:
            opening_time, closing_time = matches[0].group(1), matches[-1].group(2)
            try:
                time.fromisoformat(opening_time)
                time.fromisoformat(closing_time)
            except ValueError:
                pass
            else:
                return opening_time, closing_time
    return "07:00", "22:00"


def _exposure(tags: Mapping[str, Any]) -> str:
    if (
        tags.get("indoor") == "no"
        or tags.get("covered") == "no"
        or tags.get("location") == "outdoor"
        or tags.get("outdoor") == "yes"
    ):
        return "outdoor"
    if (
        tags.get("covered") == "yes"
        or tags.get("indoor") == "yes"
        or "building" in tags
        or "shop" in tags
    ):
        return "covered"
    if tags.get("amenity") and not (
        "building" in tags
        or tags.get("indoor") == "yes"
        or tags.get("covered") == "yes"
    ):
        return "outdoor"
    return "covered"


def _candidates_from_elements(
    elements: Sequence[Any],
    lat: float,
    lon: float,
    category: str,
    search_query: str,
    excluded_ids: set[str],
) -> list[dict[str, Any]]:
    candidates: list[dict[str, Any]] = []
    seen: set[str] = set()
    for element in elements:
        if not isinstance(element, Mapping):
            continue
        poi_id = f"{element.get('type')}/{element.get('id')}"
        if (
            poi_id in excluded_ids
            or str(element.get("id")) in excluded_ids
            or poi_id in seen
        ):
            continue

        coordinates = _coordinates(element)
        if coordinates is None:
            continue

        tags = element.get("tags", {})
        if not isinstance(tags, Mapping):
            tags = {}
        opening_hours = tags.get("opening_hours")
        open_time, close_time = _opening_times(
            str(opening_hours) if opening_hours is not None else None,
        )
        name = tags.get("name") or search_query
        candidates.append(
            {
                "poi_id": poi_id,
                "name": name,
                "category": category,
                "lat": coordinates[0],
                "lon": coordinates[1],
                "distance_m": _distance_meters(lat, lon, *coordinates),
                "open_time": open_time,
                "close_time": close_time,
                "exposure": _exposure(tags),
                "closed_override": False,
            }
        )
        seen.add(poi_id)

    candidates.sort(key=lambda candidate: candidate["distance_m"])
    return candidates


def _validated_tag_pairs(tag_pairs: Sequence[str] | None) -> list[tuple[str, str]]:
    validated: list[tuple[str, str]] = []
    seen: set[tuple[str, str]] = set()
    for pair in tag_pairs or ():
        if not isinstance(pair, str) or "=" not in pair:
            continue
        key, value = (part.strip() for part in pair.split("=", 1))
        normalized = (key, value)
        if (
            normalized not in seen
            and TAG_KEY_PATTERN.fullmatch(key)
            and TAG_VALUE_PATTERN.fullmatch(value)
        ):
            validated.append(normalized)
            seen.add(normalized)
    return validated[:12]


def _name_pattern(search_query: str) -> str:
    tokens = re.findall(r"[\w'-]+", search_query, flags=re.UNICODE)
    unique_tokens = list(dict.fromkeys(token for token in tokens if token))
    return "|".join(re.escape(token) for token in unique_tokens[:8])


def _viewbox(lat: float, lon: float) -> str:
    west = max(-180.0, lon - 0.035)
    north = min(90.0, lat + 0.035)
    east = min(180.0, lon + 0.035)
    south = max(-90.0, lat - 0.035)
    return f"{west},{north},{east},{south}"


async def _search_nominatim(
    lat: float,
    lon: float,
    category: str,
    search_query: str,
    excluded_ids: set[str],
) -> list[dict[str, Any]]:
    try:
        async with httpx.AsyncClient(timeout=8.0) as client:
            response = await client.get(
                NOMINATIM_URL,
                params={
                    "q": search_query,
                    "format": "jsonv2",
                    "limit": 20,
                    "viewbox": _viewbox(lat, lon),
                    "bounded": 1,
                },
                headers={"User-Agent": USER_AGENT},
            )
            results = parse_json_response(response, "Nominatim")
    except (httpx.HTTPError, asyncio.TimeoutError, RuntimeError):
        return []

    if not isinstance(results, list):
        return []

    candidates: list[dict[str, Any]] = []
    seen: set[str] = set()
    bounds = (
        max(-90.0, lat - 0.035),
        min(90.0, lat + 0.035),
        max(-180.0, lon - 0.035),
        min(180.0, lon + 0.035),
    )
    for result in results:
        if not isinstance(result, Mapping):
            continue
        try:
            result_lat = float(result["lat"])
            result_lon = float(result["lon"])
        except (KeyError, TypeError, ValueError):
            continue
        if not (
            bounds[0] <= result_lat <= bounds[1]
            and bounds[2] <= result_lon <= bounds[3]
        ):
            continue
        osm_type = str(result.get("osm_type") or "place").lower()
        osm_id = result.get("osm_id") or result.get("place_id")
        if osm_id is None:
            continue
        poi_id = f"{osm_type}/{osm_id}"
        if poi_id in seen or poi_id in excluded_ids or str(osm_id) in excluded_ids:
            continue
        display_name = str(result.get("display_name") or search_query)
        name = str(result.get("name") or display_name.split(",", 1)[0])
        candidates.append(
            {
                "poi_id": poi_id,
                "name": name,
                "category": category,
                "lat": result_lat,
                "lon": result_lon,
                "distance_m": _distance_meters(
                    lat,
                    lon,
                    result_lat,
                    result_lon,
                ),
                "open_time": "07:00",
                "close_time": "22:00",
                "exposure": "covered",
                "closed_override": False,
            }
        )
        seen.add(poi_id)
    candidates.sort(key=lambda candidate: candidate["distance_m"])
    return candidates


async def search_pois(
    lat: float,
    lon: float,
    category: str,
    radius_meters: int = 3500,
    closed_poi_ids: Sequence[str] | None = None,
    tag_pairs: Sequence[str] | None = None,
    search_query: str | None = None,
) -> dict[str, Any]:
    normalized_category = re.sub(r"\s+", "_", category.strip().lower())
    query = (search_query or "").strip()
    tags = _validated_tag_pairs(tag_pairs)
    if not normalized_category or not query or len(tags) < 2:
        return {
            "candidates": [],
            "hint": "A search query and at least two valid OSM key=value tags are required.",
        }
    if radius_meters <= 0:
        raise ValueError("radius_meters must be greater than zero.")

    name_pattern = _name_pattern(query)
    if not name_pattern:
        return {
            "candidates": [],
            "hint": "The search query did not contain searchable name tokens.",
        }

    excluded_ids = set(closed_poi_ids or ())
    cache_key = (
        "pois",
        round(lat, 3),
        round(lon, 3),
        normalized_category,
        radius_meters,
        tuple(tags),
        query.casefold(),
        tuple(sorted(excluded_ids)),
    )
    cached = get_cached(cache_key)
    if cached is not None:
        return cached

    candidates: list[dict[str, Any]] = []
    service_available = False
    try:
        async with httpx.AsyncClient(
            timeout=OVERPASS_CLIENT_TIMEOUT_SECONDS
        ) as client:
            tag_selectors = "\n".join(
                f'nwr["{key}"="{value}"](around:{radius_meters},{lat},{lon});'
                for key, value in tags
            )
            selectors = (
                f'{tag_selectors}\n'
                f'nwr["name"~"{name_pattern}",i]'
                f"(around:{radius_meters},{lat},{lon});"
            )
            overpass_query = (
                f"[out:json][timeout:4];({selectors});out center 8;"
            )
            elements = None
            for index, endpoint in enumerate(OVERPASS_ENDPOINTS):
                budget = (
                    OVERPASS_PRIMARY_BUDGET_SECONDS
                    if index == 0
                    else OVERPASS_FALLBACK_BUDGET_SECONDS
                )
                try:
                    response = await asyncio.wait_for(
                        client.post(
                            endpoint,
                            data={"data": overpass_query},
                        ),
                        timeout=budget,
                    )
                    payload = parse_json_response(response, "Overpass")
                    if not isinstance(payload, dict) or not isinstance(
                        payload.get("elements"),
                        list,
                    ):
                        continue
                    elements = payload["elements"]
                    service_available = True
                    break
                except (httpx.HTTPError, asyncio.TimeoutError, RuntimeError):
                    continue
            if elements is not None:
                candidates = _candidates_from_elements(
                    elements,
                    lat,
                    lon,
                    normalized_category,
                    query,
                    excluded_ids,
                )
    except httpx.HTTPError:
        service_available = False

    if len(candidates) < 2:
        fallback_candidates = await _search_nominatim(
            lat,
            lon,
            normalized_category,
            query,
            excluded_ids,
        )
        combined = {candidate["poi_id"]: candidate for candidate in candidates}
        combined.update(
            {
                candidate["poi_id"]: candidate
                for candidate in fallback_candidates
            }
        )
        candidates = sorted(
            combined.values(),
            key=lambda candidate: candidate["distance_m"],
        )

    if candidates:
        result = {"candidates": candidates[:6]}
        set_cached(cache_key, result)
    elif service_available:
        result = {
            "candidates": [],
            "hint": "No matching places were found in the bounded search area.",
        }
    else:
        result = {
            "candidates": [],
            "hint": "Overpass and Nominatim could not return matching places.",
        }
    return result

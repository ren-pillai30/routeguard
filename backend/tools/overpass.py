from __future__ import annotations

import asyncio
import math
import re
from collections.abc import Mapping, Sequence
from typing import Any

import httpx

from tools.cache import get_cached, set_cached
from tools.http_utils import parse_json_response


OVERPASS_URL = "https://overpass-api.de/api/interpreter"
OVERPASS_FALLBACK_URLS = (
    "https://overpass.kumi.systems/api/interpreter",
    "https://maps.mail.ru/osm/tools/overpass/api/interpreter",
)
OVERPASS_ENDPOINTS = (OVERPASS_URL, *OVERPASS_FALLBACK_URLS)
OVERPASS_CLIENT_TIMEOUT_SECONDS = 6.0
OVERPASS_PRIMARY_BUDGET_SECONDS = 1.5
OVERPASS_FALLBACK_BUDGET_SECONDS = 1.5

CATEGORY_FILTERS = {
    "pharmacy": ['["amenity"="pharmacy"]'],
    "supermarket": ['["shop"="supermarket"]'],
    "post_office": ['["amenity"="post_office"]', '["office"="post_office"]'],
    "courier": [
        '["amenity"="courier"]',
        '["office"="courier"]',
        '["shop"="courier"]',
    ],
    "bank": ['["amenity"="bank"]'],
    "atm": ['["amenity"="atm"]'],
    "bakery": ['["shop"="bakery"]'],
    "cafe": ['["amenity"="cafe"]'],
    "hardware": ['["shop"="hardware"]'],
}

DEFAULT_HOURS = {
    "pharmacy": ("08:00", "20:00"),
    "supermarket": ("08:00", "22:00"),
    "post_office": ("09:00", "17:00"),
    "courier": ("09:00", "18:00"),
    "bank": ("09:00", "17:00"),
    "atm": ("00:00", "23:59"),
    "bakery": ("07:00", "19:00"),
    "cafe": ("07:00", "21:00"),
    "hardware": ("08:00", "18:00"),
}

HOURS_PATTERN = re.compile(r"(?<!\d)(\d{1,2}:\d{2})\s*-\s*(\d{1,2}:\d{2})")


def _normalize_category(category: str) -> str:
    return re.sub(r"\s+", "_", category.strip().lower())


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
    category: str,
) -> tuple[str, str]:
    if opening_hours:
        normalized_hours = opening_hours.strip().lower()
        if normalized_hours == "24/7":
            return "00:00", "23:59"
        if normalized_hours in {"off", "closed"}:
            return "00:00", "00:00"

        matches = list(HOURS_PATTERN.finditer(opening_hours))
        if matches:
            return matches[0].group(1), matches[-1].group(2)
    return DEFAULT_HOURS[category]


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
    if tags.get("amenity") in {"atm", "bench", "drinking_water"}:
        return "outdoor"
    return "covered"


async def search_pois(
    lat: float,
    lon: float,
    category: str,
    radius_meters: int = 3500,
    closed_poi_ids: Sequence[str] | None = None,
) -> dict[str, Any]:
    normalized_category = _normalize_category(category)
    filters = CATEGORY_FILTERS.get(normalized_category)
    if not filters:
        return {
            "candidates": [],
            "hint": "No supported point-of-interest category was requested.",
        }
    if radius_meters <= 0:
        raise ValueError("radius_meters must be greater than zero.")

    excluded_ids = set(closed_poi_ids or ())
    cache_key = (
        "pois",
        round(lat, 3),
        round(lon, 3),
        normalized_category,
        radius_meters,
        tuple(sorted(excluded_ids)),
    )
    cached = get_cached(cache_key)
    if cached is not None:
        return cached

    selectors = "\n".join(
        f'{element_type}(around:{radius_meters},{lat},{lon}){tag_filter};'
        for element_type in ("node", "way")
        for tag_filter in filters
    )
    query = f"[out:json][timeout:4];({selectors});out center 8;"

    try:
        async with httpx.AsyncClient(
            timeout=OVERPASS_CLIENT_TIMEOUT_SECONDS
        ) as client:
            elements = None
            for index, endpoint in enumerate(OVERPASS_ENDPOINTS):
                budget = (
                    OVERPASS_PRIMARY_BUDGET_SECONDS
                    if index == 0
                    else OVERPASS_FALLBACK_BUDGET_SECONDS
                )
                try:
                    response = await asyncio.wait_for(
                        client.post(endpoint, data={"data": query}),
                        timeout=budget,
                    )
                    payload = parse_json_response(response, "Overpass")
                    if not isinstance(payload, dict) or not isinstance(
                        payload.get("elements"), list
                    ):
                        continue
                    elements = payload["elements"]
                    break
                except (httpx.HTTPError, asyncio.TimeoutError, RuntimeError):
                    continue
    except httpx.HTTPError:
        elements = None

    if elements is None:
        return {
            "candidates": [],
            "hint": "The point-of-interest service could not be reached.",
        }

    candidates: list[dict[str, Any]] = []
    for element in elements:
        if not isinstance(element, Mapping):
            continue
        poi_id = f"{element.get('type')}/{element.get('id')}"
        if poi_id in excluded_ids or str(element.get("id")) in excluded_ids:
            continue

        coordinates = _coordinates(element)
        if coordinates is None:
            continue

        tags = element.get("tags", {})
        open_time, close_time = _opening_times(
            tags.get("opening_hours"),
            normalized_category,
        )
        name = tags.get("name") or tags.get("brand") or normalized_category.replace(
            "_", " "
        ).title()
        candidates.append(
            {
                "poi_id": poi_id,
                "name": name,
                "category": normalized_category,
                "lat": coordinates[0],
                "lon": coordinates[1],
                "distance_m": _distance_meters(lat, lon, *coordinates),
                "open_time": open_time,
                "close_time": close_time,
                "exposure": _exposure(tags),
                "closed_override": False,
            }
        )

    candidates.sort(key=lambda candidate: candidate["distance_m"])
    if not candidates:
        result = {
            "candidates": [],
            "hint": "No matching places were found within the requested radius.",
        }
    else:
        result = {"candidates": candidates[:6]}
    set_cached(cache_key, result)
    return result

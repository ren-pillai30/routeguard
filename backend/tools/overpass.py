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


OVERPASS_URL = "https://overpass-api.de/api/interpreter"
OVERPASS_FALLBACK_URLS = (
    "https://overpass.kumi.systems/api/interpreter",
    "https://maps.mail.ru/osm/tools/overpass/api/interpreter",
)
OVERPASS_ENDPOINTS = (OVERPASS_URL, *OVERPASS_FALLBACK_URLS)
OVERPASS_CLIENT_TIMEOUT_SECONDS = 6.0
OVERPASS_PRIMARY_BUDGET_SECONDS = 1.5
OVERPASS_FALLBACK_BUDGET_SECONDS = 1.5

PHARMACY_FILTERS = [
    '["amenity"="pharmacy"]',
    '["shop"="chemist"]',
    '["healthcare"="pharmacy"]',
]
GROCERY_FILTERS = [
    '["shop"="supermarket"]',
    '["shop"="convenience"]',
    '["shop"="department_store"]',
    '["shop"="general"]',
]
PARCEL_FILTERS = [
    '["office"="courier"]',
    '["amenity"="post_office"]',
    '["shop"="copyshop"]',
]
BANK_FILTERS = ['["amenity"="bank"]', '["amenity"="atm"]']
BAKERY_CAFE_FILTERS = ['["shop"="bakery"]', '["amenity"="cafe"]']

CATEGORY_FILTERS = {
    "pharmacy": PHARMACY_FILTERS,
    "supermarket": GROCERY_FILTERS,
    "grocery": GROCERY_FILTERS,
    "post_office": PARCEL_FILTERS,
    "courier": PARCEL_FILTERS,
    "parcel": PARCEL_FILTERS,
    "bank": BANK_FILTERS,
    "atm": BANK_FILTERS,
    "bakery": BAKERY_CAFE_FILTERS,
    "cafe": BAKERY_CAFE_FILTERS,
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
    default_opening_time = DEFAULT_HOURS.get(
        category,
        ("08:00", "22:00"),
    )[0]
    return default_opening_time, "22:00"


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


def _candidates_from_elements(
    elements: Sequence[Any],
    lat: float,
    lon: float,
    category: str,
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
            category,
        )
        name = tags.get("name") or tags.get("brand") or category.replace(
            "_", " "
        ).title()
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


async def search_pois(
    lat: float,
    lon: float,
    category: str,
    radius_meters: int = 3500,
    closed_poi_ids: Sequence[str] | None = None,
) -> dict[str, Any]:
    normalized_category = _normalize_category(category)
    filters = CATEGORY_FILTERS.get(normalized_category)
    is_generic_category = filters is None
    if is_generic_category:
        if not re.fullmatch(r"[a-z0-9_-]+", normalized_category):
            return {
                "candidates": [],
                "hint": "No supported point-of-interest category was requested.",
            }
        filters = [
            f'["amenity"~"{normalized_category}",i]',
            f'["shop"~"{normalized_category}",i]',
            f'["office"~"{normalized_category}",i]',
        ]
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

    radii = [radius_meters]
    if is_generic_category and radius_meters < 3500:
        radii.append(3500)

    candidates: list[dict[str, Any]] = []
    service_available = False
    try:
        async with httpx.AsyncClient(
            timeout=OVERPASS_CLIENT_TIMEOUT_SECONDS
        ) as client:
            for search_radius in radii:
                selectors = "\n".join(
                    f'{element_type}(around:{search_radius},{lat},{lon}){tag_filter};'
                    for element_type in ("node", "way")
                    for tag_filter in filters
                )
                query = (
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
                if elements is None:
                    break
                service_available = True
                radius_candidates = _candidates_from_elements(
                    elements,
                    lat,
                    lon,
                    normalized_category,
                    excluded_ids,
                )
                combined = {candidate["poi_id"]: candidate for candidate in candidates}
                combined.update(
                    {
                        candidate["poi_id"]: candidate
                        for candidate in radius_candidates
                    }
                )
                candidates = sorted(
                    combined.values(),
                    key=lambda candidate: candidate["distance_m"],
                )
                if len(candidates) >= 2:
                    break
    except httpx.HTTPError:
        service_available = False

    if not service_available:
        return {
            "candidates": [],
            "hint": "The point-of-interest service could not be reached.",
        }

    if not candidates:
        result = {
            "candidates": [],
            "hint": "No matching places were found within the requested radius.",
        }
    else:
        result = {"candidates": candidates[:6]}
    set_cached(cache_key, result)
    return result

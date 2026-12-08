from __future__ import annotations

import asyncio
import math
from collections.abc import Mapping, Sequence
from typing import Any

import httpx

from schemas import Coordinate
from tools.http_utils import parse_json_response


OSRM_BASE_URL = "https://router.project-osrm.org"
MAX_CANDIDATE_LOCATIONS = 15
EARTH_RADIUS_METERS = 6_371_000.0
ROAD_DISTANCE_FACTOR = 1.35
BIKE_DURATION_FACTOR = 0.85
TRAVEL_SPEED_KMH = {"two_wheeler": 28.0, "car": 24.0}
OSRM_PROFILES = {
    "bike": "driving",
    "two_wheeler": "driving",
    "car": "driving",
    "driving": "driving",
}


def _coordinate_pair(
    coordinate: Coordinate | Mapping[str, float],
) -> tuple[float, float]:
    if isinstance(coordinate, Coordinate):
        return coordinate.lon, coordinate.lat
    return float(coordinate["lon"]), float(coordinate["lat"])


def _coordinate_path(
    coordinates: Sequence[Coordinate | Mapping[str, float]],
) -> str:
    return ";".join(
        f"{lon},{lat}" for lon, lat in map(_coordinate_pair, coordinates)
    )


def _travel_mode(value: str) -> str:
    normalized = value.strip().lower().replace("-", "_").replace(" ", "_")
    if normalized in {"bike", "two_wheeler"}:
        return "two_wheeler"
    return "car"


def _osrm_profile(travel_mode: str) -> str:
    normalized = travel_mode.strip().lower().replace("-", "_").replace(" ", "_")
    return OSRM_PROFILES.get(normalized, "driving")


def _haversine_meters(
    first: tuple[float, float],
    second: tuple[float, float],
) -> float:
    first_lon, first_lat = first
    second_lon, second_lat = second
    first_lat_radians = math.radians(first_lat)
    second_lat_radians = math.radians(second_lat)
    latitude_delta = second_lat_radians - first_lat_radians
    longitude_delta = math.radians(second_lon - first_lon)
    haversine = (
        math.sin(latitude_delta / 2) ** 2
        + math.cos(first_lat_radians)
        * math.cos(second_lat_radians)
        * math.sin(longitude_delta / 2) ** 2
    )
    return EARTH_RADIUS_METERS * 2 * math.asin(
        math.sqrt(min(1.0, haversine))
    )


def _fallback_duration_matrix(
    coordinates: Sequence[Coordinate | Mapping[str, float]],
    travel_mode: str,
    traffic_multiplier: float,
) -> list[list[float]]:
    coordinate_pairs = [_coordinate_pair(value) for value in coordinates]
    speed_kmh = TRAVEL_SPEED_KMH[_travel_mode(travel_mode)]
    return [
        [
            _haversine_meters(source, destination)
            * ROAD_DISTANCE_FACTOR
            / (speed_kmh * 1000 / 60)
            * traffic_multiplier
            for destination in coordinate_pairs
        ]
        for source in coordinate_pairs
    ]


def _nearest_indices(
    coordinates: Sequence[Coordinate | Mapping[str, float]],
) -> list[int]:
    if len(coordinates) <= MAX_CANDIDATE_LOCATIONS + 1:
        return list(range(len(coordinates)))
    origin = _coordinate_pair(coordinates[0])
    candidates = sorted(
        range(1, len(coordinates)),
        key=lambda index: _haversine_meters(
            origin,
            _coordinate_pair(coordinates[index]),
        ),
    )
    return [0, *candidates[:MAX_CANDIDATE_LOCATIONS]]


async def _request_osrm_json(
    url: str,
    params: dict[str, str],
) -> Any | None:
    try:
        async with httpx.AsyncClient(timeout=30) as client:
            response = await client.get(url, params=params)
        return parse_json_response(response, "OSRM")
    except (httpx.HTTPError, asyncio.TimeoutError, RuntimeError):
        return None


def _valid_duration_matrix(
    result: Any,
    expected_size: int,
) -> list[list[float | None]] | None:
    if not isinstance(result, dict) or result.get("code") != "Ok":
        return None
    durations = result.get("durations")
    if (
        not isinstance(durations, list)
        or len(durations) != expected_size
        or any(
            not isinstance(row, list) or len(row) != expected_size
            for row in durations
        )
    ):
        return None
    matrix: list[list[float | None]] = []
    try:
        for row in durations:
            parsed_row: list[float | None] = []
            for value in row:
                if value is None:
                    parsed_row.append(None)
                    continue
                duration = float(value)
                if not math.isfinite(duration) or duration < 0:
                    return None
                parsed_row.append(duration)
            matrix.append(parsed_row)
    except (TypeError, ValueError):
        return None
    return matrix


async def get_travel_matrix(
    coordinates: Sequence[Coordinate | Mapping[str, float]],
    traffic_multiplier: float = 1.0,
    blocked_edges: Sequence[tuple[int, int]] | None = None,
    travel_mode: str = "bike",
) -> list[list[float | None]]:
    if traffic_multiplier <= 0:
        raise ValueError("traffic_multiplier must be greater than zero.")
    if not coordinates:
        return []

    mode = _travel_mode(travel_mode)
    matrix: list[list[float | None]] = _fallback_duration_matrix(
        coordinates,
        mode,
        traffic_multiplier,
    )
    if len(coordinates) > 1:
        selected_indices = _nearest_indices(coordinates)
        selected_coordinates = [coordinates[index] for index in selected_indices]
        result = await _request_osrm_json(
            f"{OSRM_BASE_URL}/table/v1/{_osrm_profile(travel_mode)}/"
            f"{_coordinate_path(selected_coordinates)}",
            {"annotations": "duration"},
        )
        osrm_matrix = _valid_duration_matrix(result, len(selected_indices))
        if osrm_matrix is not None:
            duration_factor = traffic_multiplier * (
                BIKE_DURATION_FACTOR if mode == "two_wheeler" else 1.0
            )
            for source_position, source_index in enumerate(selected_indices):
                for destination_position, destination_index in enumerate(
                    selected_indices
                ):
                    duration = osrm_matrix[source_position][destination_position]
                    matrix[source_index][destination_index] = (
                        None if duration is None else duration / 60 * duration_factor
                    )

    for source, destination in blocked_edges or ():
        if not (
            0 <= source < len(matrix)
            and 0 <= destination < len(matrix)
        ):
            raise ValueError(
                "blocked_edges contains an out-of-range coordinate index."
            )
        matrix[source][destination] = None
        matrix[destination][source] = None
    return matrix


def _straight_line_geometry(
    coordinates: Sequence[Coordinate | Mapping[str, float]],
) -> dict[str, Any]:
    points = [[lon, lat] for lon, lat in map(_coordinate_pair, coordinates)]
    if len(points) == 1:
        points.append(points[0].copy())
    return {"type": "LineString", "coordinates": points}


async def fetch_route_geometry(
    ordered_coordinates: Sequence[Coordinate | Mapping[str, float]],
    travel_mode: str = "bike",
) -> dict[str, Any]:
    fallback = _straight_line_geometry(ordered_coordinates)
    if len(ordered_coordinates) < 2:
        return fallback

    result = await _request_osrm_json(
        f"{OSRM_BASE_URL}/route/v1/{_osrm_profile(travel_mode)}/"
        f"{_coordinate_path(ordered_coordinates)}",
        {"overview": "full", "geometries": "geojson"},
    )
    if not isinstance(result, dict) or result.get("code") != "Ok":
        return fallback
    routes = result.get("routes")
    if (
        not isinstance(routes, list)
        or not routes
        or not isinstance(routes[0], Mapping)
    ):
        return fallback
    geometry = routes[0].get("geometry")
    if (
        not isinstance(geometry, dict)
        or geometry.get("type") != "LineString"
        or not isinstance(geometry.get("coordinates"), list)
    ):
        return fallback
    return geometry

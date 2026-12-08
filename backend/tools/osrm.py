from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any

import httpx

from schemas import Coordinate
from tools.http_utils import parse_json_response


OSRM_BASE_URL = "https://router.project-osrm.org"


def _coordinate_pair(
    coordinate: Coordinate | Mapping[str, float],
) -> tuple[float, float]:
    if isinstance(coordinate, Coordinate):
        return coordinate.lon, coordinate.lat
    return float(coordinate["lon"]), float(coordinate["lat"])


def _coordinate_path(
    coordinates: Sequence[Coordinate | Mapping[str, float]],
) -> str:
    if not coordinates:
        raise ValueError("At least one coordinate is required.")
    return ";".join(
        f"{lon},{lat}" for lon, lat in map(_coordinate_pair, coordinates)
    )


async def get_travel_matrix(
    coordinates: Sequence[Coordinate | Mapping[str, float]],
    traffic_multiplier: float = 1.0,
    blocked_edges: Sequence[tuple[int, int]] | None = None,
) -> list[list[float | None]]:
    if traffic_multiplier <= 0:
        raise ValueError("traffic_multiplier must be greater than zero.")

    coordinate_path = _coordinate_path(coordinates)
    async with httpx.AsyncClient(timeout=30) as client:
        response = await client.get(
            f"{OSRM_BASE_URL}/table/v1/driving/{coordinate_path}",
            params={"annotations": "duration"},
        )
        result = parse_json_response(response, "OSRM table")

    if not isinstance(result, dict):
        raise RuntimeError("OSRM table returned an invalid response payload.")

    if result.get("code") != "Ok":
        raise RuntimeError(f"OSRM table request failed: {result.get('code')}.")

    matrix = [
        [
            None if duration is None else float(duration) / 60 * traffic_multiplier
            for duration in row
        ]
        for row in result["durations"]
    ]
    for source, destination in blocked_edges or ():
        if not (0 <= source < len(matrix) and 0 <= destination < len(matrix)):
            raise ValueError("blocked_edges contains an out-of-range coordinate index.")
        matrix[source][destination] = None
        matrix[destination][source] = None
    return matrix


async def fetch_route_geometry(
    ordered_coordinates: Sequence[Coordinate | Mapping[str, float]],
) -> dict[str, Any]:
    if len(ordered_coordinates) < 2:
        raise ValueError("At least two coordinates are required to fetch a route.")
    coordinate_path = _coordinate_path(ordered_coordinates)
    async with httpx.AsyncClient(timeout=30) as client:
        response = await client.get(
            f"{OSRM_BASE_URL}/route/v1/driving/{coordinate_path}",
            params={"overview": "full", "geometries": "geojson"},
        )
        result = parse_json_response(response, "OSRM route")

    if not isinstance(result, dict):
        raise RuntimeError("OSRM route returned an invalid response payload.")

    if result.get("code") != "Ok" or not result.get("routes"):
        raise RuntimeError(f"OSRM route request failed: {result.get('code')}.")
    return result["routes"][0]["geometry"]

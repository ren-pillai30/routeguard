from __future__ import annotations

import asyncio
import math
import os
from collections.abc import Mapping, Sequence
from datetime import datetime, timedelta
from typing import Any
from urllib.parse import quote

import httpx

from schemas import Coordinate
from tools.http_utils import parse_json_response


OSRM_BASE_URL = "https://router.project-osrm.org"
TOMTOM_ROUTING_URL = "https://api.tomtom.com/routing/1/calculateRoute"
TOMTOM_CLIENT_TIMEOUT_SECONDS = 10.0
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


def _closed_route_coordinates(
    coordinates: Sequence[Coordinate | Mapping[str, float]],
) -> list[Coordinate | Mapping[str, float]]:
    route_coordinates = list(coordinates)
    if len(route_coordinates) > 1 and _coordinate_pair(
        route_coordinates[0]
    ) != _coordinate_pair(route_coordinates[-1]):
        route_coordinates.append(route_coordinates[0])
    return route_coordinates


def _ensure_geometry_endpoints(
    geometry: dict[str, Any],
    coordinates: Sequence[Coordinate | Mapping[str, float]],
) -> dict[str, Any]:
    route_coordinates = list(geometry.get("coordinates", []))
    if len(route_coordinates) < 2 or not coordinates:
        return _straight_line_geometry(coordinates)
    first_lon, first_lat = _coordinate_pair(coordinates[0])
    last_lon, last_lat = _coordinate_pair(coordinates[-1])
    route_coordinates[0] = [first_lon, first_lat]
    route_coordinates[-1] = [last_lon, last_lat]
    return _route_geojson(route_coordinates)


def _route_geojson(
    coordinates: Sequence[Sequence[float]],
) -> dict[str, Any]:
    return {
        "type": "LineString",
        "coordinates": [list(point) for point in coordinates],
    }


def _tomtom_geometry(route: Mapping[str, Any]) -> dict[str, Any] | None:
    legs = route.get("legs")
    if not isinstance(legs, list):
        return None
    points: list[list[float]] = []
    for leg in legs:
        if not isinstance(leg, Mapping) or not isinstance(leg.get("points"), list):
            continue
        for point in leg["points"]:
            if not isinstance(point, Mapping):
                continue
            try:
                coordinate = [
                    float(point["longitude"]),
                    float(point["latitude"]),
                ]
            except (KeyError, TypeError, ValueError):
                continue
            if (
                math.isfinite(coordinate[0])
                and math.isfinite(coordinate[1])
                and -180 <= coordinate[0] <= 180
                and -90 <= coordinate[1] <= 90
                and (not points or points[-1] != coordinate)
            ):
                points.append(coordinate)
    if len(points) < 2:
        return None
    return _route_geojson(points)


def _number(value: Any) -> float | None:
    try:
        result = float(value)
    except (TypeError, ValueError):
        return None
    return result if math.isfinite(result) and result >= 0 else None


def _tomtom_depart_at(departure_iso: datetime | str | None) -> str:
    local_now = datetime.now().astimezone()
    if isinstance(departure_iso, datetime):
        requested_departure = departure_iso
    elif departure_iso:
        try:
            requested_departure = datetime.fromisoformat(
                departure_iso.replace("Z", "+00:00")
            )
        except ValueError:
            requested_departure = local_now + timedelta(minutes=1)
    else:
        requested_departure = local_now + timedelta(minutes=1)

    if requested_departure.tzinfo is None:
        requested_departure = requested_departure.replace(
            tzinfo=local_now.tzinfo
        )
    else:
        requested_departure = requested_departure.astimezone(
            local_now.tzinfo
        )
    depart_at = datetime.combine(
        local_now.date(),
        requested_departure.time(),
        tzinfo=local_now.tzinfo,
    )
    if depart_at <= local_now:
        depart_at += timedelta(days=1)
    return depart_at.isoformat(timespec="seconds")


def _traffic_delay_seconds(summary: Mapping[str, Any]) -> float:
    traffic_delay = _number(summary.get("trafficDelayInSeconds")) or 0.0
    travel_time = _number(summary.get("travelTimeInSeconds")) or 0.0
    no_traffic_time = _number(
        summary.get("noTrafficTravelTimeInSeconds")
    ) or 0.0
    return max(traffic_delay, travel_time - no_traffic_time, 0.0)


def _geometry_distance_meters(geometry: Mapping[str, Any]) -> float:
    coordinates = geometry.get("coordinates")
    if not isinstance(coordinates, list):
        return 0.0
    points = [
        (float(point[0]), float(point[1]))
        for point in coordinates
        if isinstance(point, (list, tuple))
        and len(point) >= 2
    ]
    return sum(
        _haversine_meters(start, end)
        for start, end in zip(points, points[1:])
    )


def _route_leg_durations(route: Mapping[str, Any]) -> list[float] | None:
    legs = route.get("legs")
    if not isinstance(legs, list):
        return None
    durations: list[float] = []
    for leg in legs:
        summary = leg.get("summary") if isinstance(leg, Mapping) else None
        if not isinstance(summary, Mapping):
            return None
        duration = _number(summary.get("travelTimeInSeconds"))
        if duration is None:
            return None
        durations.append(duration)
    return durations


def _fallback_route_details(
    coordinates: Sequence[Coordinate | Mapping[str, float]],
    travel_mode: str,
) -> dict[str, Any]:
    pairs = [_coordinate_pair(value) for value in coordinates]
    road_distances = [
        _haversine_meters(start, end) * ROAD_DISTANCE_FACTOR
        for start, end in zip(pairs, pairs[1:])
    ]
    speed_kmh = TRAVEL_SPEED_KMH[_travel_mode(travel_mode)]
    leg_durations = [
        distance / (speed_kmh * 1000 / 3600)
        for distance in road_distances
    ]
    return _route_details(
        _straight_line_geometry(coordinates),
        sum(leg_durations),
        0.0,
        [],
        leg_durations,
        sum(road_distances),
    )


def _route_details(
    geometry: dict[str, Any],
    travel_time_seconds: float | None = None,
    traffic_delay_seconds: float = 0.0,
    alternative_routes: list[dict[str, Any]] | None = None,
    leg_travel_times_seconds: list[float] | None = None,
    distance_meters: float | None = None,
) -> dict[str, Any]:
    return {
        "route_geojson": geometry,
        "travel_time_seconds": travel_time_seconds,
        "traffic_delay_seconds": traffic_delay_seconds,
        "alternative_routes": alternative_routes or [],
        "leg_travel_times_seconds": leg_travel_times_seconds,
        "distance_meters": distance_meters,
    }


async def _fetch_tomtom_route(
    ordered_coordinates: Sequence[Coordinate | Mapping[str, float]],
    travel_mode: str,
    departure_iso: datetime | str | None,
) -> dict[str, Any] | None:
    api_key = os.getenv("TOMTOM_API_KEY", "").strip()
    if not api_key or len(ordered_coordinates) < 2:
        return None
    waypoints = ":".join(
        f"{lat},{lon}"
        for lon, lat in map(_coordinate_pair, ordered_coordinates)
    )
    mode = "motorcycle" if _travel_mode(travel_mode) == "two_wheeler" else "car"
    depart_at = _tomtom_depart_at(departure_iso)
    route_url = (
        f"{TOMTOM_ROUTING_URL}/{quote(waypoints, safe=',:-.')}/json"
    )
    base_params = {
        "key": api_key,
        "traffic": "true",
        "computeTravelTimeFor": "all",
        "maxAlternatives": 2,
        "travelMode": mode,
        "departAt": depart_at,
    }
    try:
        async with httpx.AsyncClient(
            timeout=TOMTOM_CLIENT_TIMEOUT_SECONDS
        ) as client:
            response = await client.get(
                route_url,
                params={**base_params, "routeType": "fastest"},
            )
            payload = parse_json_response(response, "TomTom")
    except (httpx.HTTPError, asyncio.TimeoutError, RuntimeError):
        return None
    routes = payload.get("routes") if isinstance(payload, Mapping) else None
    if (
        not isinstance(routes, list)
        or not routes
        or not isinstance(routes[0], Mapping)
    ):
        return None

    primary = routes[0]
    primary_geometry = _tomtom_geometry(primary)
    summary = primary.get("summary")
    if primary_geometry is None or not isinstance(summary, Mapping):
        return None
    travel_time = _number(summary.get("travelTimeInSeconds"))
    if travel_time is None:
        return None
    traffic_delay = _traffic_delay_seconds(summary)
    primary_distance_meters = _number(summary.get("lengthInMeters"))
    if primary_distance_meters is None:
        primary_distance_meters = _geometry_distance_meters(primary_geometry)
    alternatives: list[dict[str, Any]] = []
    primary_signature = tuple(
        tuple(round(float(value), 5) for value in point)
        for point in primary_geometry["coordinates"]
    )
    route_signatures = {primary_signature}
    for index, route in enumerate(routes[1:3], start=1):
        if not isinstance(route, Mapping):
            continue
        route_summary = route.get("summary")
        geometry = _tomtom_geometry(route)
        if geometry is None or not isinstance(route_summary, Mapping):
            continue
        duration_seconds = _number(route_summary.get("travelTimeInSeconds"))
        distance_meters = _number(route_summary.get("lengthInMeters"))
        if duration_seconds is None:
            continue
        if distance_meters is None:
            distance_meters = _geometry_distance_meters(geometry)
        signature = tuple(
            tuple(round(float(value), 5) for value in point)
            for point in geometry["coordinates"]
        )
        if signature in route_signatures:
            continue
        route_signatures.add(signature)
        delay_seconds = _traffic_delay_seconds(route_summary)
        distance_km = distance_meters / 1000
        duration_mins = duration_seconds / 60
        delay_mins = delay_seconds / 60
        alternatives.append(
            {
                "route_id": str(
                    route.get("guid")
                    or route.get("id")
                    or f"alternative-{index}"
                ),
                "summary": (
                    f"{distance_km:.1f} km, {duration_mins:.0f} min, "
                    f"{delay_mins:.0f} min traffic delay"
                ),
                "duration_mins": duration_mins,
                "traffic_delay_mins": delay_mins,
                "distance_km": distance_km,
                "polyline": geometry,
            }
        )
    if not alternatives:
        try:
            async with httpx.AsyncClient(
                timeout=TOMTOM_CLIENT_TIMEOUT_SECONDS
            ) as client:
                alternative_response = await client.get(
                    route_url,
                    params={**base_params, "routeType": "shortest"},
                )
                alternative_payload = parse_json_response(
                    alternative_response,
                    "TomTom",
                )
        except (httpx.HTTPError, asyncio.TimeoutError, RuntimeError):
            alternative_payload = None
        alternative_routes = (
            alternative_payload.get("routes")
            if isinstance(alternative_payload, Mapping)
            else None
        )
        if (
            isinstance(alternative_routes, list)
            and alternative_routes
            and isinstance(alternative_routes[0], Mapping)
        ):
            shortest_route = alternative_routes[0]
            shortest_geometry = _tomtom_geometry(shortest_route)
            shortest_summary = shortest_route.get("summary")
            if (
                shortest_geometry is not None
                and isinstance(shortest_summary, Mapping)
            ):
                shortest_signature = tuple(
                    tuple(round(float(value), 5) for value in point)
                    for point in shortest_geometry["coordinates"]
                )
                if shortest_signature not in route_signatures:
                    duration_seconds = _number(
                        shortest_summary.get("travelTimeInSeconds")
                    )
                    shortest_distance = _number(
                        shortest_summary.get("lengthInMeters")
                    )
                    if duration_seconds is not None:
                        if shortest_distance is None:
                            shortest_distance = _geometry_distance_meters(
                                shortest_geometry
                            )
                        delay_seconds = _traffic_delay_seconds(shortest_summary)
                        distance_km = shortest_distance / 1000
                        alternatives.append(
                            {
                                "route_id": "shortest-alternative",
                                "summary": (
                                    f"Shortest alternative, {distance_km:.1f} km, "
                                    f"{duration_seconds / 60:.0f} min"
                                ),
                                "duration_mins": duration_seconds / 60,
                                "traffic_delay_mins": delay_seconds / 60,
                                "distance_km": distance_km,
                                "polyline": shortest_geometry,
                            }
                        )
    return _route_details(
        primary_geometry,
        travel_time,
        traffic_delay,
        alternatives,
        _route_leg_durations(primary),
        primary_distance_meters,
    )


async def _fetch_osrm_route(
    ordered_coordinates: Sequence[Coordinate | Mapping[str, float]],
    travel_mode: str,
) -> dict[str, Any]:
    if len(ordered_coordinates) < 2:
        return _fallback_route_details(ordered_coordinates, travel_mode)

    result = await _request_osrm_json(
        f"{OSRM_BASE_URL}/route/v1/{_osrm_profile(travel_mode)}/"
        f"{_coordinate_path(ordered_coordinates)}",
        {"overview": "full", "geometries": "geojson"},
    )
    if not isinstance(result, dict) or result.get("code") != "Ok":
        return _fallback_route_details(ordered_coordinates, travel_mode)
    routes = result.get("routes")
    if (
        not isinstance(routes, list)
        or not routes
        or not isinstance(routes[0], Mapping)
    ):
        return _fallback_route_details(ordered_coordinates, travel_mode)
    route = routes[0]
    geometry = route.get("geometry")
    if (
        not isinstance(geometry, dict)
        or geometry.get("type") != "LineString"
        or not isinstance(geometry.get("coordinates"), list)
    ):
        return _fallback_route_details(ordered_coordinates, travel_mode)
    duration_factor = (
        BIKE_DURATION_FACTOR
        if _travel_mode(travel_mode) == "two_wheeler"
        else 1.0
    )
    legs = route.get("legs")
    leg_durations: list[float] | None = None
    if isinstance(legs, list):
        parsed_durations = [
            _number(leg.get("duration")) if isinstance(leg, Mapping) else None
            for leg in legs
        ]
        if all(duration is not None for duration in parsed_durations):
            leg_durations = [
                float(duration) * duration_factor
                for duration in parsed_durations
                if duration is not None
            ]
    distance_meters = _number(route.get("distance"))
    if distance_meters is None:
        distance_meters = _geometry_distance_meters(geometry)
    travel_time_seconds = _number(route.get("duration"))
    if travel_time_seconds is not None:
        travel_time_seconds *= duration_factor
    return _route_details(
        geometry,
        travel_time_seconds,
        0.0,
        [],
        leg_durations,
        distance_meters,
    )


async def fetch_route_geometry(
    ordered_coordinates: Sequence[Coordinate | Mapping[str, float]],
    travel_mode: str = "bike",
    departure_iso: datetime | str | None = None,
) -> dict[str, Any]:
    route_coordinates = _closed_route_coordinates(ordered_coordinates)
    tomtom_route = await _fetch_tomtom_route(
        route_coordinates,
        travel_mode,
        departure_iso,
    )
    route_result = (
        tomtom_route
        if tomtom_route is not None
        else await _fetch_osrm_route(route_coordinates, travel_mode)
    )
    route_result["route_geojson"] = _ensure_geometry_endpoints(
        route_result["route_geojson"],
        route_coordinates,
    )
    return route_result

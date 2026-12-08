from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from datetime import datetime, time, timedelta, timezone
from itertools import permutations, product
from math import isfinite
from typing import Any


DEFAULT_SERVICE_MINUTES = 10.0
RAIN_EXPOSURE_THRESHOLD = 50.0
OPENING_HOURS_PATTERN = re.compile(
    r"(?<!\d)(\d{1,2}:\d{2})\s*-\s*(\d{1,2}:\d{2})"
)


def _as_mapping(value: Any) -> dict[str, Any]:
    if isinstance(value, Mapping):
        return dict(value)
    if hasattr(value, "model_dump"):
        return value.model_dump()
    if hasattr(value, "dict"):
        return value.dict()
    raise TypeError("Solver inputs must be mappings or Pydantic models.")


def _parse_datetime(value: Any) -> datetime:
    if isinstance(value, datetime):
        parsed = value
    elif isinstance(value, str):
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    else:
        raise TypeError("Schedule timestamps must be ISO strings or datetimes.")
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=timezone.utc)
    return parsed


def _category(value: Any) -> str:
    return str(value).strip().lower().replace(" ", "_")


def _normalized_close_time(candidate: Mapping[str, Any]) -> str:
    if "opening_hours" in candidate:
        opening_hours = candidate.get("opening_hours")
        if opening_hours is None:
            return "22:00"
        normalized_hours = str(opening_hours).strip().lower()
        if not normalized_hours or normalized_hours == "24/7":
            return "22:00"
        if normalized_hours in {"off", "closed"}:
            return "00:00"
        if not OPENING_HOURS_PATTERN.search(str(opening_hours)):
            return "22:00"

    close_time = candidate.get("close_time")
    try:
        time.fromisoformat(str(close_time))
    except (TypeError, ValueError):
        return "22:00"
    return str(close_time)


def _candidate_groups(
    candidate_pois: Any,
) -> tuple[dict[str, list[dict[str, Any]]], list[dict[str, Any]]]:
    groups: dict[str, list[dict[str, Any]]] = {}
    ordered_candidates: list[dict[str, Any]] = []

    if isinstance(candidate_pois, Mapping):
        entries = []
        for category, values in candidate_pois.items():
            if isinstance(values, Mapping) and "candidates" in values:
                values = values["candidates"]
            if isinstance(values, Sequence) and not isinstance(values, (str, bytes)):
                entries.extend((_as_mapping(value), str(category)) for value in values)
            elif isinstance(values, Mapping):
                entries.append((_as_mapping(values), str(category)))
    elif isinstance(candidate_pois, Sequence) and not isinstance(candidate_pois, (str, bytes)):
        entries = [(_as_mapping(value), "") for value in candidate_pois]
    else:
        raise TypeError("candidate_pois must be a sequence or category mapping.")

    seen: set[str] = set()
    for candidate, group_category in entries:
        candidate_category = _category(candidate.get("category") or group_category)
        if not candidate_category:
            raise ValueError("Each POI candidate must have a category.")
        candidate["category"] = candidate_category
        poi_id = str(candidate.get("poi_id", ""))
        if not poi_id:
            raise ValueError("Each POI candidate must have a poi_id.")
        candidate["close_time"] = _normalized_close_time(candidate)
        if poi_id not in seen:
            candidate["_matrix_index"] = len(ordered_candidates) + 1
            ordered_candidates.append(candidate)
            seen.add(poi_id)
        else:
            candidate["_matrix_index"] = next(
                item["_matrix_index"]
                for item in ordered_candidates
                if item["poi_id"] == poi_id
            )
        groups.setdefault(candidate_category, []).append(candidate)

    for candidates in groups.values():
        candidates.sort(key=lambda candidate: float(candidate.get("distance_m", 0)))
    return groups, ordered_candidates


def _weather_windows(weather_windows: Any) -> list[dict[str, Any]]:
    if weather_windows is None:
        return []
    if isinstance(weather_windows, Mapping):
        weather_windows = weather_windows.get("windows", [])
    windows = []
    for value in weather_windows:
        window = _as_mapping(value)
        window["_start"] = _parse_datetime(window["start_iso"])
        window["_end"] = _parse_datetime(window["end_iso"])
        window["_probability"] = float(
            window.get(
                "precipitation_probability",
                window.get("precipitation_probability_percent", 0),
            )
        )
        if window["_end"] < window["_start"]:
            raise ValueError("Weather window end_iso must not precede start_iso.")
        windows.append(window)
    return windows


def _rain_minutes(
    start: datetime,
    end: datetime,
    windows: Sequence[dict[str, Any]],
) -> float:
    exposed_minutes = 0.0
    for window in windows:
        if window["_probability"] < RAIN_EXPOSURE_THRESHOLD:
            continue
        overlap_start = max(start, window["_start"])
        overlap_end = min(end, window["_end"])
        if overlap_end > overlap_start:
            exposed_minutes += (overlap_end - overlap_start).total_seconds() / 60
    return exposed_minutes


def _close_datetime(close_time: Any, schedule_start: datetime) -> datetime:
    try:
        close_clock = time.fromisoformat(str(close_time))
    except (TypeError, ValueError):
        close_clock = time(22, 0)
    return datetime.combine(
        schedule_start.date(),
        close_clock,
        tzinfo=schedule_start.tzinfo,
    )


def _matrix_duration(
    travel_matrix: Sequence[Sequence[Any]],
    source_index: int,
    destination_index: int,
) -> float | None:
    value = travel_matrix[source_index][destination_index]
    if value is None:
        return None
    duration = float(value)
    if not isfinite(duration) or duration < 0:
        raise ValueError("Travel matrix durations must be finite and non-negative.")
    return duration


def _failure(
    errand: dict[str, Any],
    reason: str,
    action: str,
    completed_stops: int,
    violation_minutes: float,
    poi: dict[str, Any] | None = None,
) -> dict[str, Any]:
    bottleneck = {
        "item_id": errand.get("item_id"),
        "name": errand.get("name"),
        "category": errand.get("category"),
    }
    if poi is not None:
        bottleneck["poi_id"] = poi.get("poi_id")
        bottleneck["poi_name"] = poi.get("name")
    return {
        "bottleneck_stop": bottleneck,
        "failure_reason": reason,
        "suggested_action": action,
        "_completed_stops": completed_stops,
        "_violation_minutes": violation_minutes,
    }


def verify_and_solve_itinerary(
    origin: Any,
    errands: Sequence[Any],
    candidate_pois: Any,
    travel_matrix: Sequence[Sequence[Any]],
    weather_windows: Any,
    departure_iso: str,
    deadline_iso: str,
    travel_mode: str = "bike",
) -> dict[str, Any]:
    schedule_start = _parse_datetime(departure_iso)
    deadline = _parse_datetime(deadline_iso)
    if deadline <= schedule_start:
        raise ValueError("deadline_iso must be later than departure_iso.")

    errand_items = [_as_mapping(errand) for errand in errands]
    weather = _weather_windows(weather_windows)
    max_rain_probability = max(
        (window["_probability"] for window in weather),
        default=0.0,
    )

    if not errand_items:
        return {
            "status": "FEASIBLE",
            "ordered_stops": [],
            "dropped_errands": [],
            "return_leg_mins": 0.0,
            "total_mins": 0.0,
            "deadline_margin_mins": (
                deadline - schedule_start
            ).total_seconds() / 60,
            "rain_exposure_score": 0.0,
            "max_rain_prob": max_rain_probability,
        }

    _as_mapping(origin)
    groups, ordered_candidates = _candidate_groups(candidate_pois)
    origin_index = 0
    choices: list[list[dict[str, Any]]] = []
    active_errands: list[dict[str, Any]] = []
    dropped_optional: list[dict[str, Any]] = []
    failures: list[dict[str, Any]] = []
    for errand in errand_items:
        category = _category(errand.get("category", ""))
        category_candidates = groups.get(category, [])
        open_candidates = [
            candidate
            for candidate in category_candidates
            if not candidate.get("closed_override", False)
        ][:3]
        if open_candidates:
            active_errands.append(errand)
            choices.append(open_candidates)
        else:
            failure = _failure(
                errand,
                (
                    "All candidate locations for this errand are marked closed."
                    if category_candidates
                    else "No candidate locations were provided for this category."
                ),
                (
                    "Search for another open location in this category."
                    if category_candidates
                    else "Search for nearby locations in this category or remove the errand."
                ),
                0,
                0,
                category_candidates[0] if category_candidates else None,
            )
            if errand.get("optional", False):
                dropped_optional.append(errand)
                continue
            return {
                "status": "INFEASIBLE",
                **{
                    key: value
                    for key, value in failure.items()
                    if not key.startswith("_")
                },
            }

    if not active_errands:
        return {
            "status": "FEASIBLE",
            "ordered_stops": [],
            "dropped_errands": dropped_optional,
            "return_leg_mins": 0.0,
            "total_mins": 0.0,
            "deadline_margin_mins": (
                deadline - schedule_start
            ).total_seconds() / 60,
            "rain_exposure_score": 0.0,
            "max_rain_prob": max_rain_probability,
        }

    required_matrix_size = len(ordered_candidates) + 1
    if len(travel_matrix) < required_matrix_size or any(
        len(row) < required_matrix_size for row in travel_matrix
    ):
        raise ValueError(
            "travel_matrix must use origin at index 0 followed by unique POIs "
            "in candidate input order."
        )

    best: dict[str, Any] | None = None
    for assignment in product(*choices):
        if len({candidate["poi_id"] for candidate in assignment}) != len(assignment):
            continue
        for route in permutations(zip(active_errands, assignment)):
            current_time = schedule_start
            previous_index = origin_index
            total_minutes = 0.0
            rain_score = 0.0
            ordered_stops: list[dict[str, Any]] = []
            route_failed = False

            for errand, candidate in route:
                destination_index = candidate["_matrix_index"]
                travel_minutes = _matrix_duration(
                    travel_matrix,
                    previous_index,
                    destination_index,
                )
                if travel_minutes is None:
                    failures.append(
                        _failure(
                            errand,
                            "No travel route is available to this location.",
                            "Choose another candidate location or recalculate the travel matrix.",
                            len(ordered_stops),
                            0,
                            candidate,
                        )
                    )
                    route_failed = True
                    break

                arrival = current_time + timedelta(minutes=travel_minutes)
                service_minutes = float(
                    errand.get("service_minutes", DEFAULT_SERVICE_MINUTES)
                )
                if not isfinite(service_minutes) or service_minutes < 0:
                    raise ValueError(
                        "Errand service_minutes must be finite and non-negative."
                    )
                departure = arrival + timedelta(minutes=service_minutes)
                close_time = _close_datetime(candidate["close_time"], schedule_start)
                if departure > close_time:
                    failures.append(
                        _failure(
                            errand,
                            "The errand cannot be completed before the location closes.",
                            "Choose an earlier departure or another location with later hours.",
                            len(ordered_stops),
                            (departure - close_time).total_seconds() / 60,
                            candidate,
                        )
                    )
                    route_failed = True
                    break

                if _category(travel_mode) == "bike":
                    rain_score += _rain_minutes(current_time, arrival, weather)
                if candidate.get("exposure") == "outdoor":
                    rain_score += _rain_minutes(arrival, departure, weather)

                ordered_stops.append(
                    {
                        "errand": errand,
                        "poi": {
                            key: value
                            for key, value in candidate.items()
                            if not key.startswith("_")
                        },
                        "arrival_iso": arrival.isoformat(),
                        "departure_iso": departure.isoformat(),
                        "travel_time_minutes": travel_minutes,
                        "service_minutes": service_minutes,
                    }
                )
                total_minutes += travel_minutes + service_minutes
                current_time = departure
                previous_index = destination_index

            if route_failed:
                continue

            return_leg = _matrix_duration(
                travel_matrix,
                previous_index,
                origin_index,
            )
            if return_leg is None:
                last_errand, last_candidate = route[-1]
                failures.append(
                    _failure(
                        last_errand,
                        "No return route to the origin is available.",
                        "Choose a location with a reachable return route or recalculate the travel matrix.",
                        len(ordered_stops),
                        0,
                        last_candidate,
                    )
                )
                continue

            return_arrival = current_time + timedelta(minutes=return_leg)
            if return_arrival > deadline:
                last_errand, last_candidate = route[-1]
                failures.append(
                    _failure(
                        last_errand,
                        "The route, including the return leg to the origin, misses the deadline.",
                        "Leave earlier, reduce the errands, or choose closer locations.",
                        len(ordered_stops),
                        (return_arrival - deadline).total_seconds() / 60,
                        last_candidate,
                    )
                )
                continue

            if _category(travel_mode) == "bike":
                rain_score += _rain_minutes(current_time, return_arrival, weather)
            total_with_return = total_minutes + return_leg
            result = {
                "status": "FEASIBLE",
                "ordered_stops": ordered_stops,
                "return_leg_mins": return_leg,
                "total_mins": total_with_return,
                "deadline_margin_mins": (
                    deadline - return_arrival
                ).total_seconds() / 60,
                "rain_exposure_score": rain_score,
                "max_rain_prob": max_rain_probability,
            }
            objective = (total_with_return + rain_score, total_with_return)
            if best is None or objective < best["_objective"]:
                result["_objective"] = objective
                best = result

    if best is not None:
        best.pop("_objective")
        best["dropped_errands"] = dropped_optional
        return best

    optional_errands = [
        errand for errand in active_errands if errand.get("optional", False)
    ]
    if optional_errands:
        dropped = min(
            optional_errands,
            key=lambda errand: int(errand.get("priority", 0)),
        )
        remaining_errands = [
            errand
            for errand in active_errands
            if errand.get("item_id") != dropped.get("item_id")
        ]
        result = verify_and_solve_itinerary(
            origin,
            remaining_errands,
            candidate_pois,
            travel_matrix,
            weather_windows,
            departure_iso,
            deadline_iso,
            travel_mode,
        )
        if result.get("status") == "FEASIBLE":
            result["dropped_errands"] = [
                *dropped_optional,
                *result.get("dropped_errands", []),
                dropped,
            ]
            return result

    if not failures:
        first_errand = errand_items[0]
        failures.append(
            _failure(
                first_errand,
                "No unique POI assignment is available for all errands.",
                "Search for additional locations or remove a duplicate errand.",
                0,
                0,
            )
        )

    closest_failure = max(
        failures,
        key=lambda failure: (
            failure["_completed_stops"],
            -failure["_violation_minutes"],
        ),
    )
    return {
        "status": "INFEASIBLE",
        **{
            key: value
            for key, value in closest_failure.items()
            if not key.startswith("_")
        },
    }

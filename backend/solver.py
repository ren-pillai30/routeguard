from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from datetime import date, datetime, time, timedelta, tzinfo
from itertools import combinations, permutations, product
from math import isfinite
from typing import Any


DEFAULT_SERVICE_MINUTES = 10.0
DEFAULT_OPEN_MINUTES = 7 * 60
DEFAULT_CLOSE_MINUTES = 22 * 60
MINUTES_PER_DAY = 24 * 60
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
    return parsed.replace(tzinfo=None)


def _timezone(value: Any) -> tzinfo | None:
    if isinstance(value, datetime):
        return value.tzinfo
    if isinstance(value, str):
        return datetime.fromisoformat(value.replace("Z", "+00:00")).tzinfo
    return None


def _category(value: Any) -> str:
    return re.sub(r"[\s-]+", "_", str(value).strip().lower())


def _categories_match(errand_category: Any, poi_category: Any) -> bool:
    errand = _category(errand_category)
    poi = _category(poi_category)
    return bool(errand and poi and (errand == poi or errand in poi or poi in errand))


def _clock_minutes(value: Any) -> int | None:
    if isinstance(value, datetime):
        return value.hour * 60 + value.minute
    if isinstance(value, time):
        return value.hour * 60 + value.minute
    if value is None:
        return None
    text = str(value).strip()
    if not text:
        return None
    try:
        parsed_datetime = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        parsed_datetime = None
    if parsed_datetime is not None:
        return parsed_datetime.hour * 60 + parsed_datetime.minute
    try:
        parsed_time = time.fromisoformat(text)
    except ValueError:
        match = OPENING_HOURS_PATTERN.search(text)
        if match is None:
            return None
        try:
            parsed_time = time.fromisoformat(match.group(1))
        except ValueError:
            return None
    return parsed_time.hour * 60 + parsed_time.minute


def _opening_minutes(candidate: Mapping[str, Any]) -> int:
    opening = _clock_minutes(candidate.get("open_time"))
    if opening is not None:
        return opening
    opening_hours = str(candidate.get("opening_hours") or "").strip().lower()
    if opening_hours == "24/7":
        return 0
    matches = list(OPENING_HOURS_PATTERN.finditer(opening_hours))
    if matches:
        parsed = _clock_minutes(matches[0].group(1))
        if parsed is not None:
            return parsed
    return DEFAULT_OPEN_MINUTES


def _closing_minutes(candidate: Mapping[str, Any]) -> int:
    opening_hours = str(candidate.get("opening_hours") or "").strip().lower()
    if opening_hours in {"off", "closed"}:
        return 0
    closing = _clock_minutes(candidate.get("close_time"))
    if closing is not None:
        return closing
    matches = list(OPENING_HOURS_PATTERN.finditer(opening_hours))
    if matches:
        parsed = _clock_minutes(matches[-1].group(2))
        if parsed is not None:
            return parsed
    return DEFAULT_CLOSE_MINUTES


def _format_minutes(value: int) -> str:
    normalized = value % MINUTES_PER_DAY
    return f"{normalized // 60:02d}:{normalized % 60:02d}"


def _schedule_datetime(schedule_date: date, minute: float) -> datetime:
    return datetime.combine(schedule_date, time.min) + timedelta(minutes=minute)


def _schedule_iso(
    schedule_date: date,
    minute: float,
    schedule_timezone: tzinfo | None,
) -> str:
    value = _schedule_datetime(schedule_date, minute)
    if schedule_timezone is not None:
        value = value.replace(tzinfo=schedule_timezone)
    return value.isoformat()


def _service_window(
    arrival: float,
    opening: int,
    closing: int,
) -> tuple[float, float]:
    day_start = int(arrival // MINUTES_PER_DAY) * MINUTES_PER_DAY
    opening_time = day_start + opening
    closing_time = day_start + closing
    if closing <= opening:
        closing_time += MINUTES_PER_DAY
    if arrival < opening_time:
        arrival = opening_time
    elif arrival > closing_time:
        arrival = opening_time + MINUTES_PER_DAY
        closing_time += MINUTES_PER_DAY
    return arrival, closing_time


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
    elif isinstance(candidate_pois, Sequence) and not isinstance(
        candidate_pois,
        (str, bytes),
    ):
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
        open_minutes = _opening_minutes(candidate)
        close_minutes = _closing_minutes(candidate)
        candidate["open_time"] = _format_minutes(open_minutes)
        candidate["close_time"] = _format_minutes(close_minutes)
        candidate["_open_minutes"] = open_minutes
        candidate["_close_minutes"] = close_minutes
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
            window["_end"] += timedelta(days=1)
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


def _closest_failure(failures: Sequence[dict[str, Any]]) -> dict[str, Any] | None:
    if not failures:
        return None
    return max(
        failures,
        key=lambda failure: (
            failure["_completed_stops"],
            -failure["_violation_minutes"],
        ),
    )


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
    schedule_date = schedule_start.date()
    schedule_timezone = _timezone(departure_iso)
    start_minutes = schedule_start.hour * 60 + schedule_start.minute
    deadline_time = _parse_datetime(deadline_iso)
    deadline_minutes = deadline_time.hour * 60 + deadline_time.minute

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
            "deadline_margin_mins": deadline_minutes - start_minutes,
            "rain_exposure_score": 0.0,
            "max_rain_prob": max_rain_probability,
            "infeasible_reason": None,
        }

    _as_mapping(origin)
    groups, ordered_candidates = _candidate_groups(candidate_pois)
    choices_by_errand: dict[int, list[dict[str, Any]]] = {}
    unavailable: list[int] = []
    failures: list[dict[str, Any]] = []
    for errand_index, errand in enumerate(errand_items):
        category = _category(errand.get("category", ""))
        category_candidates = [
            candidate
            for candidate_category, candidates in groups.items()
            if _categories_match(category, candidate_category)
            for candidate in candidates
        ]
        if errand.get("is_specific_place"):
            item_id = str(errand.get("item_id", ""))
            category_candidates = [
                candidate
                for candidate in category_candidates
                if item_id in candidate.get("errand_item_ids", [])
            ]
        unique_candidates = {
            candidate["poi_id"]: candidate for candidate in category_candidates
        }
        category_candidates = sorted(
            unique_candidates.values(),
            key=lambda candidate: float(candidate.get("distance_m", 0)),
        )
        open_candidates = [
            candidate
            for candidate in category_candidates
            if not candidate.get("closed_override", False)
            and candidate["_close_minutes"] > 0
        ][:3]
        if open_candidates:
            choices_by_errand[errand_index] = open_candidates
            continue
        unavailable.append(errand_index)
        failures.append(
            _failure(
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
        )

    required_matrix_size = len(ordered_candidates) + 1
    if choices_by_errand and (
        len(travel_matrix) < required_matrix_size
        or any(len(row) < required_matrix_size for row in travel_matrix)
    ):
        raise ValueError(
            "travel_matrix must use origin at index 0 followed by unique POIs "
            "in candidate input order."
        )

    def evaluate_subset(
        errand_indices: Sequence[int],
    ) -> tuple[dict[str, Any] | None, list[dict[str, Any]]]:
        if not errand_indices:
            return (
                {
                    "status": "FEASIBLE",
                    "ordered_stops": [],
                    "return_leg_mins": 0.0,
                    "total_mins": 0.0,
                    "deadline_margin_mins": deadline_minutes - start_minutes,
                    "rain_exposure_score": 0.0,
                    "max_rain_prob": max_rain_probability,
                },
                [],
            )

        subset_failures: list[dict[str, Any]] = []
        best: dict[str, Any] | None = None
        subset_choices = [choices_by_errand[index] for index in errand_indices]
        for assignment in product(*subset_choices):
            if len({candidate["poi_id"] for candidate in assignment}) != len(assignment):
                continue
            paired_errands = list(zip(errand_indices, assignment))
            for route in permutations(paired_errands):
                current_minute = float(start_minutes)
                previous_index = 0
                total_minutes = 0.0
                rain_score = 0.0
                ordered_stops: list[dict[str, Any]] = []
                route_failed = False

                for errand_index, candidate in route:
                    errand = errand_items[errand_index]
                    destination_index = candidate["_matrix_index"]
                    travel_minutes = _matrix_duration(
                        travel_matrix,
                        previous_index,
                        destination_index,
                    )
                    if travel_minutes is None:
                        subset_failures.append(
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

                    transit_arrival = current_minute + travel_minutes
                    arrival, close_minute = _service_window(
                        transit_arrival,
                        candidate["_open_minutes"],
                        candidate["_close_minutes"],
                    )
                    service_minutes = float(
                        errand.get("service_minutes", DEFAULT_SERVICE_MINUTES)
                    )
                    if not isfinite(service_minutes) or service_minutes < 0:
                        raise ValueError(
                            "Errand service_minutes must be finite and non-negative."
                        )
                    service_minutes = min(service_minutes, DEFAULT_SERVICE_MINUTES)
                    departure = arrival + service_minutes
                    if departure > close_minute:
                        subset_failures.append(
                            _failure(
                                errand,
                                "The errand cannot be completed before the location closes.",
                                "Choose an earlier departure or another location with later hours.",
                                len(ordered_stops),
                                departure - close_minute,
                                candidate,
                            )
                        )
                        route_failed = True
                        break

                    if _category(travel_mode) in {"bike", "two_wheeler"}:
                        rain_score += _rain_minutes(
                            _schedule_datetime(schedule_date, current_minute),
                            _schedule_datetime(schedule_date, transit_arrival),
                            weather,
                        )
                    if candidate.get("exposure") == "outdoor":
                        rain_score += _rain_minutes(
                            _schedule_datetime(schedule_date, arrival),
                            _schedule_datetime(schedule_date, departure),
                            weather,
                        )

                    ordered_stops.append(
                        {
                            "errand": errand,
                            "poi": {
                                key: value
                                for key, value in candidate.items()
                                if not key.startswith("_")
                            },
                            "arrival_iso": _schedule_iso(
                                schedule_date,
                                arrival,
                                schedule_timezone,
                            ),
                            "departure_iso": _schedule_iso(
                                schedule_date,
                                departure,
                                schedule_timezone,
                            ),
                            "travel_time_minutes": travel_minutes,
                            "service_minutes": service_minutes,
                        }
                    )
                    total_minutes += departure - current_minute
                    current_minute = departure
                    previous_index = destination_index

                if route_failed:
                    continue

                return_leg = _matrix_duration(
                    travel_matrix,
                    previous_index,
                    0,
                )
                if return_leg is None:
                    last_errand_index, last_candidate = route[-1]
                    subset_failures.append(
                        _failure(
                            errand_items[last_errand_index],
                            "No return route to the origin is available.",
                            "Choose a location with a reachable return route or recalculate the travel matrix.",
                            len(ordered_stops),
                            0,
                            last_candidate,
                        )
                    )
                    continue

                return_arrival = current_minute + return_leg
                if return_arrival > deadline_minutes:
                    last_errand_index, last_candidate = route[-1]
                    subset_failures.append(
                        _failure(
                            errand_items[last_errand_index],
                            "The route, including the return leg to the origin, misses the deadline.",
                            "Leave earlier, reduce the errands, or choose closer locations.",
                            len(ordered_stops),
                            return_arrival - deadline_minutes,
                            last_candidate,
                        )
                    )
                    continue

                if _category(travel_mode) in {"bike", "two_wheeler"}:
                    rain_score += _rain_minutes(
                        _schedule_datetime(schedule_date, current_minute),
                        _schedule_datetime(schedule_date, return_arrival),
                        weather,
                    )
                total_with_return = total_minutes + return_leg
                result = {
                    "status": "FEASIBLE",
                    "ordered_stops": ordered_stops,
                    "return_leg_mins": return_leg,
                    "total_mins": total_with_return,
                    "deadline_margin_mins": deadline_minutes - return_arrival,
                    "rain_exposure_score": rain_score,
                    "max_rain_prob": max_rain_probability,
                }
                objective = (total_with_return + rain_score, total_with_return)
                if best is None or objective < best["_objective"]:
                    result["_objective"] = objective
                    best = result

        if best is not None:
            best.pop("_objective")
        return best, subset_failures

    available_indices = list(choices_by_errand)
    priority_order = sorted(
        available_indices,
        key=lambda index: (
            int(errand_items[index].get("priority", 0)),
            index,
        ),
    )
    closest_failure = _closest_failure(failures)
    unavailable_set = set(unavailable)
    for drop_count in range(len(available_indices) + 1):
        for dropped_available in combinations(priority_order, drop_count):
            dropped_indices = unavailable_set | set(dropped_available)
            kept_indices = [
                index
                for index in available_indices
                if index not in dropped_indices
            ]
            result, subset_failures = evaluate_subset(kept_indices)
            failures.extend(subset_failures)
            candidate_failure = _closest_failure(subset_failures)
            if candidate_failure is not None and (
                closest_failure is None
                or (
                    candidate_failure["_completed_stops"],
                    -candidate_failure["_violation_minutes"],
                )
                > (
                    closest_failure["_completed_stops"],
                    -closest_failure["_violation_minutes"],
                )
            ):
                closest_failure = candidate_failure
            if result is None:
                continue

            dropped_errands = [
                errand_items[index]
                for index in range(len(errand_items))
                if index in dropped_indices
            ]
            infeasible_reason = None
            if dropped_errands:
                reasons: list[str] = []
                if unavailable:
                    unavailable_names = ", ".join(
                        str(
                            errand_items[index].get("name")
                            or errand_items[index].get("category")
                        )
                        for index in unavailable
                    )
                    reasons.append(
                        f"No open candidate POIs matched: {unavailable_names}."
                    )
                dropped_due_to_constraints = [
                    errand_items[index] for index in dropped_available
                ]
                if dropped_due_to_constraints:
                    dropped_names = ", ".join(
                        str(errand.get("name") or errand.get("category"))
                        for errand in dropped_due_to_constraints
                    )
                    deadline_failure = any(
                        "deadline" in failure["failure_reason"].lower()
                        for failure in failures
                    )
                    if deadline_failure:
                        reasons.append(
                            "The full errand set could not meet the hard deadline; "
                            f"dropped lower-priority errands: {dropped_names}."
                        )
                    else:
                        reasons.append(
                            "The full errand set was infeasible; "
                            f"dropped lower-priority errands: {dropped_names}."
                        )
                infeasible_reason = " ".join(reasons)
                result["status"] = "DEGRADED"
            result["dropped_errands"] = dropped_errands
            result["infeasible_reason"] = infeasible_reason
            result["failure_reason"] = infeasible_reason
            if closest_failure is not None:
                result["bottleneck_stop"] = {
                    key: value
                    for key, value in closest_failure["bottleneck_stop"].items()
                    if value is not None
                }
                result["suggested_action"] = closest_failure["suggested_action"]
            return result

    first_errand = errand_items[0]
    failure_reason = (
        closest_failure["failure_reason"]
        if closest_failure
        else "No feasible itinerary was found."
    )
    return {
        "status": "INFEASIBLE",
        "ordered_stops": [],
        "dropped_errands": [],
        "total_mins": 0.0,
        "return_leg_mins": 0.0,
        "deadline_margin_mins": 0.0,
        "rain_exposure_score": 0.0,
        "max_rain_prob": max_rain_probability,
        "bottleneck_stop": (
            {
                key: value
                for key, value in closest_failure["bottleneck_stop"].items()
                if value is not None
            }
            if closest_failure
            else {
                "item_id": first_errand.get("item_id"),
                "name": first_errand.get("name"),
                "category": first_errand.get("category"),
            }
        ),
        "failure_reason": failure_reason,
        "infeasible_reason": failure_reason,
        "suggested_action": (
            closest_failure["suggested_action"]
            if closest_failure
            else "Review the itinerary constraints and candidate POIs."
        ),
    }

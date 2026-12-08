from __future__ import annotations

import asyncio
import inspect
import json
import math
import os
import re
import time
import uuid
from pathlib import Path

from dotenv import load_dotenv

env_path = Path(__file__).resolve().parent / ".env"
load_dotenv(dotenv_path=env_path, override=True)

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any, Literal

from fastapi.encoders import jsonable_encoder
from google import genai
from google.genai import types
from pydantic import BaseModel, Field, field_validator

from schemas import (
    AlternativeRoute,
    DiffSummary,
    DisruptRequest,
    DisruptResponse,
    ErrandItem,
    ItineraryPlan,
    PlanRequest,
    PlanResponse,
    POICandidate,
    ScheduledStop,
    TraceStep,
)
from solver import verify_and_solve_itinerary
from tools import (
    fetch_route_geometry,
    geocode_location,
    get_travel_matrix,
    get_weather_window,
    search_pois,
)


MODEL_NAME = "gemini-3.5-flash-lite"
GEMINI_RETRY_DELAYS = (1, 2, 3)
GEMINI_MAX_ATTEMPTS = len(GEMINI_RETRY_DELAYS) + 1
DEFAULT_SEARCH_RADIUS_METERS = 3500
DEFAULT_SEARCH_RADIUS_KM = DEFAULT_SEARCH_RADIUS_METERS / 1000
EXPLICIT_DISTANCE_PATTERN = re.compile(
    r"(?<![\w.])(\d+(?:\.\d+)?)\s*"
    r"(km|kilometers?|kilometres?|mi|miles?|meters?|metres?|m)(?!\w)",
    re.IGNORECASE,
)
RAIN_PRIORITY_THRESHOLD = 40.0
RAIN_SURGE_PROBABILITY = 90.0
RAIN_SURGE_DURATION_MINUTES = 15
DEFAULT_TRAFFIC_MULTIPLIER = 1.65
DEFAULT_TRAFFIC_DELAY_MINUTES = 25.0
API_KEY_PLACEHOLDERS = (
    "your_api_key",
    "your_key",
    "your key",
    "your_gemini_api_key",
    "your-google-api-key",
    "your-gemini-api-key",
    "insert_api_key",
    "insert-api-key",
    "replace_me",
    "replace-me",
    "replace-with-your-api-key",
    "placeholder",
    "change_me",
    "change-me",
    "changeme",
)
TracePhase = Literal["THINK", "TOOL_CALL", "OBSERVE", "REFLECT", "FINALIZE"]


class PromptErrand(BaseModel):
    name: str = Field(min_length=1)
    category: str = Field(min_length=1)
    tag_pairs: list[str] = Field(min_length=2, max_length=3)
    search_query: str = Field(min_length=1)
    is_specific_place: bool
    priority: int = 0
    optional: bool = False

    @field_validator("tag_pairs")
    @classmethod
    def validate_tag_pairs(cls, values: list[str]) -> list[str]:
        if any(
            "=" not in pair
            or not pair.split("=", 1)[0].strip()
            or not pair.split("=", 1)[1].strip()
            for pair in values
        ):
            raise ValueError("Each tag pair must use the key=value format.")
        return values


class PromptInterpretation(BaseModel):
    origin_query: str = Field(min_length=1)
    errands: list[PromptErrand] = Field(min_length=1)
    search_radius_km: float = Field(ge=0.5, allow_inf_nan=False)


class GeminiTransientError(RuntimeError):
    pass


def _is_gemini_transient_error(error: Exception) -> bool:
    code_values = [
        str(value)
        for value in (
            getattr(error, "code", None),
            getattr(error, "status_code", None),
            getattr(error, "status", None),
        )
        if value is not None
    ]
    details = f"{error} {' '.join(code_values)}".upper()
    return (
        "UNAVAILABLE" in details
        or "RESOURCE_EXHAUSTED" in details
        or "NOT_FOUND" in details
        or bool(re.search(r"\b(?:404|429|503)\b", details))
    )


async def _generate_content_with_resilience(
    client: Any,
    model: str,
    **kwargs: Any,
) -> Any:
    for attempt in range(GEMINI_MAX_ATTEMPTS):
        try:
            return await client.aio.models.generate_content(
                model=model,
                **kwargs,
            )
        except Exception as exc:
            if not _is_gemini_transient_error(exc):
                raise
            if attempt == GEMINI_MAX_ATTEMPTS - 1:
                raise GeminiTransientError(
                    "Gemini generation failed after transient service errors."
                ) from exc
            await asyncio.sleep(GEMINI_RETRY_DELAYS[attempt])
    raise GeminiTransientError(
        "Gemini generation failed for all configured models."
    )


SYSTEM_INSTRUCTIONS = """
You are RouteGuard's itinerary planning and disruption recovery agent. Use the
declared tools to gather current place, weather, and travel data and verify every
itinerary with verify_and_solve_itinerary. Keep concise working-memory notes
about candidate places, weather, closures, traffic, radius tried, solver
failures, and dropped optional errands. Do not claim a route is feasible unless
the solver verifies it. After an empty place search, expand the inferred radius
proportionally unless the user supplied an explicit radius. If a stop would
close before the visit can finish, search expanded-radius alternatives for that
category. At precipitation
probability of 40% or greater, investigate covered places first. On constraint
conflict, search closer corridor alternatives first; if still infeasible, drop
the lowest-priority errand or any errand with no open candidate POI, then
re-run the solver for the largest feasible subset. Fetch route GeoJSON with
fetch_route_geometry before finalizing a feasible or degraded itinerary, and
include its traffic delay and available alternatives in the final response.
Explain actions with concise rationale, not hidden reasoning. Batch independent
function calls in one turn instead of making one
tool call per iteration. For initial planning with an origin_query, Turn 1 must
call only geocode_location. Turn 2 must call search_pois once for each
specific-place errand and once for each unique generic category, plus
get_weather_window in the same response, with all calls issued together. Never
split those searches or the weather lookup across turns. When the origin is
already known, issue that same batch in Turn 1. For recovery
with a known origin, issue that batch immediately. When those results are
available, call get_travel_matrix with candidate_ids,
then verify_and_solve_itinerary with its matrix_id. Candidate, weather, and
matrix data are retained in backend working memory. If the solver reports
FEASIBLE or DEGRADED, call fetch_route_geometry next and finalize immediately after it
succeeds. Use tool result statuses and IDs as authoritative. Pass matrix_id
from get_travel_matrix to the solver; do not resend candidate lists, weather
windows, or matrix values. Pass route_id from the
solver result to fetch_route_geometry; the backend uses its verified stop order.
Derive two or three standard OpenStreetMap key=value tag pairs and a concise
search_query for every errand. Also set is_specific_place to true only when the
user names a particular venue or landmark, and false for a generic category.
For a specific place, use its exact name as search_query and pass
is_specific_place=true to search_pois so it returns only that named place.
Pass both tag_pairs and search_query to search_pois. Use globally applicable
OSM tags and dynamic query terms; do not use fixed category dictionaries or
regional brand names. Do not repeat completed
calls without changed inputs. For each initial request, infer search_radius_km
from the user's stated distance, requested area, and available time window.
Honor an explicit distance exactly. Use a smaller neighborhood radius for a
short local schedule and a wider radius for cross-town, corridor, or 90-minute-
plus schedules. Pass the selected search_radius_km to every search_pois call.
""".strip()


def _function_declaration(
    name: str,
    description: str,
    properties: dict[str, Any],
    required: list[str],
) -> types.FunctionDeclaration:
    return types.FunctionDeclaration(
        name=name,
        description=description,
        parameters_json_schema={
            "type": "object",
            "properties": properties,
            "required": required,
        },
    )


_coordinate_schema = {
    "type": "object",
    "properties": {
        "lat": {"type": "number"},
        "lon": {"type": "number"},
    },
    "required": ["lat", "lon"],
}
_errand_schema = {
    "type": "object",
    "properties": {
        "item_id": {"type": "string"},
        "name": {"type": "string"},
        "category": {"type": "string"},
        "priority": {"type": "integer"},
        "optional": {"type": "boolean"},
        "service_minutes": {"type": "number"},
    },
    "required": ["item_id", "name", "category"],
}
_poi_schema = {
    "type": "object",
    "properties": {
        "poi_id": {"type": "string"},
        "name": {"type": "string"},
        "category": {"type": "string"},
        "lat": {"type": "number"},
        "lon": {"type": "number"},
        "distance_m": {"type": "number"},
        "open_time": {"type": "string"},
        "close_time": {"type": "string"},
        "exposure": {"type": "string", "enum": ["covered", "outdoor"]},
        "closed_override": {"type": "boolean"},
    },
    "required": [
        "poi_id",
        "name",
        "category",
        "lat",
        "lon",
        "distance_m",
        "open_time",
        "close_time",
        "exposure",
        "closed_override",
    ],
}
_weather_window_schema = {
    "type": "object",
    "properties": {
        "start_iso": {"type": "string"},
        "end_iso": {"type": "string"},
        "precipitation_probability": {"type": "number"},
        "precipitation_mm": {"type": "number"},
    },
    "required": [
        "start_iso",
        "end_iso",
        "precipitation_probability",
        "precipitation_mm",
    ],
}
_matrix_schema = {
    "type": "array",
    "items": {"type": "array", "items": {"type": ["number", "null"]}},
}

FUNCTION_DECLARATIONS = [
    _function_declaration(
        "geocode_location",
        "Resolve a place name or address into latitude and longitude.",
        {"query": {"type": "string"}},
        ["query"],
    ),
    _function_declaration(
        "search_pois",
        "Find nearby category candidates or one exact named place within the requested radius.",
        {
            "lat": {"type": "number"},
            "lon": {"type": "number"},
            "category": {"type": "string"},
            "tag_pairs": {
                "type": "array",
                "items": {"type": "string"},
                "minItems": 2,
                "maxItems": 12,
            },
            "search_query": {"type": "string"},
            "is_specific_place": {"type": "boolean"},
            "radius_meters": {"type": "integer"},
            "search_radius_km": {"type": "number"},
            "closed_poi_ids": {"type": "array", "items": {"type": "string"}},
        },
        [
            "lat",
            "lon",
            "category",
            "tag_pairs",
            "search_query",
            "is_specific_place",
        ],
    ),
    _function_declaration(
        "get_weather_window",
        "Get precipitation forecasts for the itinerary time window.",
        {
            "lat": {"type": "number"},
            "lon": {"type": "number"},
            "start_iso": {"type": "string"},
            "end_iso": {"type": "string"},
            "weather_override": {"type": "object"},
        },
        ["lat", "lon", "start_iso", "end_iso"],
    ),
    _function_declaration(
        "get_travel_matrix",
        "Get OSRM durations for the candidate POI IDs in working memory.",
        {
            "candidate_ids": {
                "type": "array",
                "items": {"type": "string"},
            },
            "coordinates": {
                "type": "array",
                "items": _coordinate_schema,
            },
            "traffic_multiplier": {"type": "number"},
            "travel_mode": {"type": "string"},
            "blocked_edges": {
                "type": "array",
                "items": {
                    "type": "array",
                    "items": {"type": "integer"},
                    "minItems": 2,
                    "maxItems": 2,
                },
            },
        },
        ["candidate_ids"],
    ),
    _function_declaration(
        "verify_and_solve_itinerary",
        "Verify the saved candidate, weather, and matrix data against the schedule.",
        {
            "origin": _coordinate_schema,
            "errands": {"type": "array", "items": _errand_schema},
            "candidate_pois": {"type": "array", "items": _poi_schema},
            "travel_matrix": _matrix_schema,
            "matrix_id": {"type": "string"},
            "weather_windows": {
                "type": "array",
                "items": _weather_window_schema,
            },
            "departure_iso": {"type": "string"},
            "deadline_iso": {"type": "string"},
            "travel_mode": {"type": "string"},
        },
        ["matrix_id"],
    ),
    _function_declaration(
        "fetch_route_geometry",
        "Fetch a traffic-aware primary route and alternative route suggestions.",
        {
            "route_id": {"type": "string"},
            "ordered_coordinates": {
                "type": "array",
                "items": _coordinate_schema,
            },
            "travel_mode": {"type": "string"},
        },
        ["route_id"],
    ),
]

GENAI_TOOLS = [types.Tool(function_declarations=FUNCTION_DECLARATIONS)]


@dataclass
class SessionState:
    session_id: str = field(default_factory=lambda: str(uuid.uuid4()))
    working_memory: dict[str, Any] = field(default_factory=dict)
    trace: list[TraceStep] = field(default_factory=list)
    contents: list[types.Content] = field(default_factory=list)
    iteration: int = 0
    plan: ItineraryPlan | None = None
    final_rationale: str = ""


SESSIONS: dict[str, SessionState] = {}


def _dump(value: Any) -> Any:
    return jsonable_encoder(value)


def _mapping(value: Any) -> dict[str, Any]:
    if isinstance(value, Mapping):
        return dict(value)
    if hasattr(value, "model_dump"):
        return value.model_dump(mode="json")
    if hasattr(value, "dict"):
        return value.dict()
    raise TypeError("Expected a mapping or Pydantic model.")


def _category(value: str) -> str:
    return value.strip().lower().replace(" ", "_")


def _point(value: Any) -> dict[str, float]:
    coordinate = _mapping(value)
    return {"lat": float(coordinate["lat"]), "lon": float(coordinate["lon"])}


def _parse_datetime(value: Any) -> datetime:
    if isinstance(value, datetime):
        parsed = value
    else:
        parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=timezone.utc)
    return parsed


def _record(
    state: SessionState,
    iteration: int,
    phase: TracePhase,
    thought: str,
    latency_ms: float,
    tool_name: str | None = None,
    tool_args: dict[str, Any] | None = None,
    tool_result_summary: str | None = None,
) -> None:
    state.trace.append(
        TraceStep(
            iteration=iteration,
            phase=phase,
            thought=thought,
            tool_name=tool_name,
            tool_args=_dump(tool_args) if tool_args is not None else None,
            tool_result_summary=tool_result_summary,
            latency_ms=max(0.0, latency_ms),
        )
    )


def _summary(result: Any) -> str:
    if isinstance(result, Mapping):
        if "candidates" in result:
            candidate_ids = result.get("candidate_ids") or [
                candidate.get("id") or candidate.get("poi_id")
                for candidate in result["candidates"]
                if isinstance(candidate, Mapping)
                and (candidate.get("id") or candidate.get("poi_id"))
            ]
            status = "ok" if candidate_ids else "empty"
            return (
                f"status={status}; candidate_count={len(candidate_ids)}; "
                f"candidate_ids={candidate_ids}"
            )
        if "error" in result:
            return (
                f"status=error; error={str(result.get('error'))[:120]}; "
                f"hint={str(result.get('hint', ''))[:120]}"
            )
        if "windows" in result:
            window_ids = []
            for window in result["windows"]:
                window_data = _mapping(window)
                if window_data.get("start_iso"):
                    window_ids.append(str(_dump(window_data["start_iso"])))
            return (
                f"status=ok; weather_window_count={len(window_ids)}; "
                f"window_ids={window_ids[:6]}; "
                f"max_precipitation_probability="
                f"{result.get('max_precipitation_probability', 0)}%"
            )
        if "routes" in result:
            return "status=ok; route_id=active_route; route geometry received"
        if result.get("type") == "LineString" and "coordinates" in result:
            return (
                "status=ok; route_id=active_route; "
                f"coordinate_count={len(result['coordinates'])}"
            )
        if result.get("status"):
            ordered_poi_ids = [
                stop["poi"]["poi_id"]
                for stop in result.get("ordered_stops", [])
                if stop.get("poi", {}).get("poi_id")
            ]
            result_ids = (
                result.get("candidate_ids")
                or result.get("ordered_poi_ids")
                or result.get("dropped_errand_ids")
                or ordered_poi_ids
                or [
                    result[key]
                    for key in ("origin_id", "weather_id", "matrix_id", "route_id")
                    if result.get(key)
                ]
            )
            return (
                f"status={result['status']}; "
                f"ids={result_ids}"
                + (
                    f"; infeasible_reason={result['infeasible_reason']}"
                    if result.get("infeasible_reason")
                    else ""
                )
            )
        if "lat" in result and "lon" in result:
            return (
                "status=ok; origin_id=origin; "
                f"coordinates={result['lat']},{result['lon']}"
            )
        return "status=ok; result_received"
    if isinstance(result, Sequence) and not isinstance(result, (str, bytes)):
        if result and isinstance(result[0], Sequence):
            return (
                f"status=ok; matrix_id=travel_matrix; rows={len(result)}; "
                f"columns={len(result[0])}"
            )
        return f"{len(result)} entries"
    return str(result)[:240]


def _candidate_list(state: SessionState) -> list[dict[str, Any]]:
    candidates: list[dict[str, Any]] = []
    candidate_indexes: dict[str, int] = {}
    for category, group in state.working_memory.get("candidate_pois", {}).items():
        for candidate in group:
            poi_id = str(candidate["poi_id"])
            errand_item_ids = set(candidate.get("errand_item_ids", []))
            if poi_id in candidate_indexes:
                existing = candidates[candidate_indexes[poi_id]]
                errand_item_ids.update(existing.get("errand_item_ids", []))
                if errand_item_ids:
                    existing["errand_item_ids"] = sorted(errand_item_ids)
                continue
            normalized = dict(candidate)
            normalized["category"] = _category(
                str(normalized.get("category") or category)
            )
            if errand_item_ids:
                normalized["errand_item_ids"] = sorted(errand_item_ids)
            candidates.append(normalized)
            candidate_indexes[poi_id] = len(candidates) - 1
    return candidates


def _weather_windows(state: SessionState) -> list[dict[str, Any]]:
    return list(state.working_memory.get("weather_windows", []))


def _summary_data(state: SessionState) -> dict[str, Any]:
    memory = state.working_memory
    return {
        "purpose": memory.get("purpose"),
        "origin": _dump(memory.get("origin")),
        "origin_query": memory.get("origin_query"),
        "errands": _dump(memory.get("errands", [])),
        "poi_search_metadata": memory.get("poi_search_metadata", {}),
        "departure_iso": _dump(memory.get("departure_iso")),
        "deadline_iso": _dump(memory.get("deadline_iso")),
        "travel_mode": memory.get("travel_mode", "bike"),
        "search_radius_km": memory.get(
            "search_radius_km",
            DEFAULT_SEARCH_RADIUS_KM,
        ),
        "search_radius_explicit": memory.get(
            "search_radius_explicit",
            False,
        ),
        "candidate_counts": {
            category: len(candidates)
            for category, candidates in memory.get("candidate_pois", {}).items()
        },
        "search_radii_meters": memory.get("radius_by_category", {}),
        "weather_max_probability": memory.get("max_rain_probability", 0.0),
        "closed_poi_ids": sorted(memory.get("closed_poi_ids", set())),
        "recovery_action": memory.get("recovery_action"),
        "last_solver_result": memory.get("last_solver_result"),
        "dropped_item_ids": [
            errand["item_id"] for errand in memory.get("dropped_errands", [])
        ],
    }


class ReActAgentRunner:
    max_iterations = 7
    model_name = MODEL_NAME

    def __init__(self, client: Any | None = None) -> None:
        if client is not None:
            self.client = client
            return
        api_key = (
            os.getenv("GEMINI_API_KEY") or os.getenv("GOOGLE_API_KEY") or ""
        ).strip().strip('"').strip("'")
        normalized_api_key = api_key.casefold()
        if not api_key or any(
            placeholder in normalized_api_key
            for placeholder in API_KEY_PLACEHOLDERS
        ):
            raise RuntimeError(
                "Set a non-placeholder GEMINI_API_KEY or GOOGLE_API_KEY "
                "in backend/.env."
            )
        self.client = genai.Client(api_key=api_key)

    def _append_trace(
        self,
        state: SessionState,
        iteration: int,
        phase: TracePhase,
        thought: str,
        latency_ms: float = 0.0,
        tool_name: str | None = None,
        tool_args: dict[str, Any] | None = None,
        tool_result_summary: str | None = None,
    ) -> None:
        _record(
            state,
            iteration,
            phase,
            thought,
            latency_ms,
            tool_name,
            tool_args,
            tool_result_summary,
        )

    def _prioritize_covered_candidates(self, state: SessionState) -> None:
        if not state.working_memory.get("prioritize_covered"):
            return
        for category, candidates in list(
            state.working_memory.get("candidate_pois", {}).items()
        ):
            state.working_memory["candidate_pois"][category] = sorted(
                candidates,
                key=lambda candidate: (
                    candidate.get("exposure") != "covered",
                    float(candidate.get("distance_m", 0)),
                ),
            )

    async def _invoke(
        self,
        state: SessionState,
        iteration: int,
        tool_name: str,
        arguments: dict[str, Any],
        function: Any,
    ) -> Any:
        started = time.perf_counter()
        result = function(**arguments)
        if inspect.isawaitable(result):
            result = await result
        latency_ms = (time.perf_counter() - started) * 1000
        self._append_trace(
            state,
            iteration,
            "TOOL_CALL",
            f"Called {tool_name}.",
            latency_ms,
            tool_name,
            arguments,
        )
        self._append_trace(
            state,
            iteration,
            "OBSERVE",
            f"Observed the result of {tool_name}.",
            0.0,
            tool_name,
            tool_result_summary=f"tool_id={tool_name}; {_summary(result)}",
        )
        return result

    async def _search(
        self,
        state: SessionState,
        iteration: int,
        arguments: dict[str, Any],
    ) -> dict[str, Any]:
        category = _category(str(arguments["category"]))
        initial_radius = round(
            float(
                state.working_memory.get(
                    "search_radius_km",
                    DEFAULT_SEARCH_RADIUS_KM,
                )
            )
            * 1000
        )
        expanded_radii = _expanded_search_radii(initial_radius)
        search_metadata = state.working_memory.get(
            "poi_search_metadata",
            {},
        ).get(category, {})
        requested_query = str(arguments.get("search_query", "")).strip()
        specific_searches = search_metadata.get("specific_searches", [])
        specific_search = next(
            (
                search
                for search in specific_searches
                if (
                    arguments.get("errand_item_id") is not None
                    and search.get("item_id") == arguments.get("errand_item_id")
                )
                or (
                    str(search.get("search_query", "")).casefold()
                    == requested_query.casefold()
                )
            ),
            None,
        )
        if (
            specific_search is None
            and len(specific_searches) == 1
            and (
                "is_specific_place" not in arguments
                or bool(arguments.get("is_specific_place"))
            )
        ):
            specific_search = specific_searches[0]
        is_specific_place = bool(
            arguments.get("is_specific_place")
            or specific_search is not None
        )
        specific_errand_item_id = (
            specific_search.get("item_id")
            if isinstance(specific_search, Mapping)
            else arguments.get("errand_item_id")
        )
        tag_pairs = list(
            dict.fromkeys(
                [
                    *search_metadata.get("tag_pairs", []),
                    *(arguments.get("tag_pairs") or []),
                ]
            )
        )
        if is_specific_place:
            search_query = (
                requested_query
                or str(
                    specific_search.get("search_query", "")
                    if isinstance(specific_search, Mapping)
                    else search_metadata.get("search_query", "")
                ).strip()
            )
        else:
            search_query = " ".join(
                dict.fromkeys(
                    value
                    for value in (
                        str(
                            search_metadata.get("generic_search_query")
                            or search_metadata.get("search_query", "")
                        ).strip(),
                        requested_query,
                    )
                    if value
                )
            )
        origin = _point(state.working_memory.get("origin") or {
            "lat": arguments["lat"],
            "lon": arguments["lon"],
        })
        radius_by_category = state.working_memory.setdefault("radius_by_category", {})
        next_search_radius_by_category = state.working_memory.setdefault(
            "next_search_radius_by_category", {}
        )
        current_radius = arguments.get("radius_meters")
        if current_radius is None:
            current_radius = next_search_radius_by_category.get(
                category,
                radius_by_category.get(
                    category,
                    round(
                        float(
                            arguments.get(
                                "search_radius_km",
                                state.working_memory.get(
                                    "search_radius_km",
                                    DEFAULT_SEARCH_RADIUS_KM,
                                ),
                            )
                        )
                        * 1000
                    ),
                ),
            )
        current_radius = int(current_radius)
        if state.working_memory.get("search_radius_explicit"):
            current_radius = round(
                float(
                    state.working_memory.get(
                        "search_radius_km",
                        DEFAULT_SEARCH_RADIUS_KM,
                    )
                )
                * 1000
            )
        pending_category = state.working_memory.get("expand_radius_category")
        if pending_category == category:
            if state.working_memory.get("search_radius_explicit"):
                current_radius = radius_by_category.get(
                    category,
                    round(
                        float(
                            state.working_memory.get(
                                "search_radius_km",
                                DEFAULT_SEARCH_RADIUS_KM,
                            )
                        )
                        * 1000
                    ),
                )
            else:
                previous_radius = radius_by_category.get(
                    category,
                    initial_radius,
                )
                current_radius = next(
                    (
                        radius
                        for radius in expanded_radii
                        if radius > previous_radius
                    ),
                    previous_radius,
                )
            state.working_memory.pop("expand_radius_category", None)
        if state.working_memory.get("search_radius_explicit"):
            next_search_radius_by_category.pop(category, None)

        radii = [current_radius]
        result: dict[str, Any] = {"candidates": []}
        used_radius = current_radius
        for radius in radii:
            used_radius = radius
            search_args = {
                "lat": origin["lat"],
                "lon": origin["lon"],
                "category": category,
                "radius_meters": radius,
                "search_radius_km": radius / 1000,
                "closed_poi_ids": sorted(
                    state.working_memory.get("closed_poi_ids", set())
                ),
                "tag_pairs": tag_pairs,
                "search_query": search_query,
                "is_specific_place": is_specific_place,
            }
            result = await self._invoke(
                state,
                iteration,
                "search_pois",
                search_args,
                search_pois,
            )
            if result.get("candidates"):
                break

        radius_by_category[category] = used_radius
        candidates = [
            _mapping(candidate)
            for candidate in result.get("candidates", [])
            if candidate.get("poi_id")
            not in state.working_memory.get("closed_poi_ids", set())
        ]
        if is_specific_place:
            candidates = candidates[:1]
            if specific_errand_item_id is None:
                matching_errand = next(
                    (
                        errand
                        for errand in state.working_memory.get("errands", [])
                        if _category(str(errand.get("category", "")))
                        == category
                        and errand.get("is_specific_place")
                    ),
                    None,
                )
                if matching_errand is not None:
                    specific_errand_item_id = matching_errand.get("item_id")
            if specific_errand_item_id is not None:
                for candidate in candidates:
                    candidate["errand_item_ids"] = [specific_errand_item_id]
        next_radius = (
            None
            if state.working_memory.get("search_radius_explicit")
            else next(
                (
                    radius
                    for radius in expanded_radii
                    if radius > used_radius
                ),
                None,
            )
        )
        if candidates:
            next_search_radius_by_category.pop(category, None)
        elif next_radius is not None:
            next_search_radius_by_category[category] = next_radius
        else:
            next_search_radius_by_category.pop(category, None)
        if state.working_memory.get("prioritize_covered"):
            candidates.sort(
                key=lambda candidate: (
                    candidate.get("exposure") != "covered",
                    float(candidate.get("distance_m", 0)),
                )
            )
        candidate_groups = state.working_memory.setdefault("candidate_pois", {})
        existing_candidates = candidate_groups.get(category, [])
        if is_specific_place:
            preserved_candidates = [
                candidate
                for candidate in existing_candidates
                if specific_errand_item_id
                not in candidate.get("errand_item_ids", [])
            ]
        else:
            preserved_candidates = [
                candidate
                for candidate in existing_candidates
                if candidate.get("errand_item_ids")
            ]
        merged_candidates: dict[str, dict[str, Any]] = {}
        for candidate in [*preserved_candidates, *candidates]:
            poi_id = str(candidate["poi_id"])
            existing = merged_candidates.get(poi_id)
            if existing is None:
                merged_candidates[poi_id] = dict(candidate)
                continue
            errand_item_ids = set(existing.get("errand_item_ids", []))
            errand_item_ids.update(candidate.get("errand_item_ids", []))
            if errand_item_ids:
                existing["errand_item_ids"] = sorted(errand_item_ids)
        candidate_groups[category] = list(merged_candidates.values())
        state.working_memory["recovery_action"] = (
            f"searched {category} within {used_radius}m"
        )
        if not candidates and next_radius is None:
            state.working_memory["recovery_action"] = (
                f"no open {category} locations found within {used_radius}m"
            )
        if candidates and used_radius > initial_radius:
            state.working_memory["healed"] = True
        compact_candidates = [
            {
                "id": candidate["poi_id"],
                "name": candidate["name"],
                "lat": candidate["lat"],
                "lon": candidate["lon"],
                "is_covered": candidate["exposure"] == "covered",
                "closing_time": candidate["close_time"],
            }
            for candidate in sorted(
                candidates,
                key=lambda candidate: float(candidate.get("distance_m", 0)),
            )[:4]
        ]
        return {
            "tool_id": "search_pois",
            "status": "ok" if candidates else "empty",
            "category": category,
            "candidates": compact_candidates,
            "candidate_ids": [
                candidate["poi_id"]
                for candidate in candidates
            ],
            "radius_meters": used_radius,
            "next_radius_meters": next_radius if not candidates else None,
            "hint": result.get("hint"),
        }

    def _weather_override(
        self,
        state: SessionState,
        windows: Sequence[Any],
    ) -> list[dict[str, Any]]:
        surge_start_value = state.working_memory.get("rain_surge_at")
        if surge_start_value is None:
            return [_mapping(window) for window in windows]

        surge_start = _parse_datetime(surge_start_value)
        surge_end = surge_start + timedelta(minutes=RAIN_SURGE_DURATION_MINUTES)
        probability = float(
            state.working_memory.get(
                "rain_surge_probability",
                RAIN_SURGE_PROBABILITY,
            )
        )
        updated: list[dict[str, Any]] = []
        surge_covered = False
        for value in windows:
            window = _mapping(value)
            start = _parse_datetime(window["start_iso"])
            end = _parse_datetime(window["end_iso"])
            split_points = sorted(
                {
                    start,
                    end,
                    *(
                        [surge_start]
                        if start < surge_start < end
                        else []
                    ),
                    *(
                        [surge_end]
                        if start < surge_end < end
                        else []
                    ),
                }
            )
            for segment_start, segment_end in zip(split_points, split_points[1:]):
                is_surge = segment_start < surge_end and segment_end > surge_start
                updated.append(
                    {
                        **window,
                        "start_iso": segment_start,
                        "end_iso": segment_end,
                        "precipitation_probability": (
                            probability
                            if is_surge
                            else float(window["precipitation_probability"])
                        ),
                    }
                )
                surge_covered = surge_covered or is_surge

        if not surge_covered:
            updated.append(
                {
                    "start_iso": surge_start,
                    "end_iso": surge_end,
                    "precipitation_probability": probability,
                    "precipitation_mm": 0.0,
                }
            )
        updated.sort(key=lambda window: _parse_datetime(window["start_iso"]))
        return updated

    async def _get_weather(
        self,
        state: SessionState,
        iteration: int,
        arguments: dict[str, Any],
    ) -> dict[str, Any]:
        origin = _point(state.working_memory.get("origin") or arguments)
        weather_args = {
            "lat": origin["lat"],
            "lon": origin["lon"],
            "start_iso": _parse_datetime(
                state.working_memory.get(
                    "departure_iso",
                    arguments["start_iso"],
                )
            ).isoformat(),
            "end_iso": _parse_datetime(
                state.working_memory.get(
                    "deadline_iso",
                    arguments["end_iso"],
                )
            ).isoformat(),
        }
        result = await self._invoke(
            state,
            iteration,
            "get_weather_window",
            weather_args,
            get_weather_window,
        )
        windows = self._weather_override(state, result.get("windows", []))
        max_probability = max(
            (
                float(window.get("precipitation_probability", 0))
                for window in windows
            ),
            default=0.0,
        )
        state.working_memory["weather_windows"] = windows
        state.working_memory["max_rain_probability"] = max_probability
        state.working_memory["prioritize_covered"] = (
            max_probability >= RAIN_PRIORITY_THRESHOLD
        )
        self._prioritize_covered_candidates(state)
        return {
            "tool_id": "get_weather_window",
            "status": "ok" if windows else "empty",
            "weather_id": f"weather:{state.session_id[:8]}",
            "window_count": len(windows),
            "max_precipitation_probability": max_probability,
            "rain_alert": result.get("rain_alert", False),
            "advisory": result.get("advisory"),
            "covered_poi_priority": state.working_memory["prioritize_covered"],
        }

    def _coordinates_for_matrix(self, state: SessionState) -> list[dict[str, float]]:
        origin = _point(state.working_memory["origin"])
        coordinates = [origin]
        seen: set[str] = set()
        for candidate in _candidate_list(state):
            poi_id = candidate["poi_id"]
            if poi_id not in seen:
                coordinates.append(
                    {"lat": float(candidate["lat"]), "lon": float(candidate["lon"])}
                )
                seen.add(poi_id)
        return coordinates

    def _apply_traffic_delay(
        self,
        state: SessionState,
        matrix: list[list[float | None]],
        candidates: Sequence[dict[str, Any]],
    ) -> list[list[float | None]]:
        memory = state.working_memory
        if memory.get("purpose") != "disruption" or memory.get(
            "disruption_type"
        ) != "traffic_delay":
            return matrix

        plan = memory["previous_plan"]
        candidate_indices = {
            candidate["poi_id"]: index
            for index, candidate in enumerate(candidates, start=1)
        }
        route_indices = [0]
        for stop in plan.stops:
            if stop.poi.poi_id in candidate_indices:
                route_indices.append(candidate_indices[stop.poi.poi_id])
        route_indices.append(0)
        bottleneck: tuple[int, int] | None = None
        longest_duration = -1.0
        for source, destination in zip(route_indices, route_indices[1:]):
            duration = matrix[source][destination]
            if duration is not None and duration > longest_duration:
                bottleneck = (source, destination)
                longest_duration = duration
        if bottleneck is not None:
            source, destination = bottleneck
            matrix[source][destination] = (
                float(matrix[source][destination])
                + float(memory.get("traffic_delay_minutes", DEFAULT_TRAFFIC_DELAY_MINUTES))
            )
            memory["traffic_bottleneck_edge"] = [source, destination]
        return matrix

    async def _get_matrix(
        self,
        state: SessionState,
        iteration: int,
        arguments: dict[str, Any],
    ) -> list[list[float | None]]:
        candidates = _candidate_list(state)
        coordinates = (
            self._coordinates_for_matrix(state)
            if state.working_memory.get("origin") is not None
            else [_point(value) for value in arguments["coordinates"]]
        )
        multiplier = float(
            state.working_memory.get(
                "traffic_multiplier",
                arguments.get("traffic_multiplier", 1.0),
            )
        )
        travel_mode = str(
            state.working_memory.get(
                "travel_mode",
                arguments.get("travel_mode", "bike"),
            )
        )
        matrix_args = {
            "coordinates": coordinates,
            "traffic_multiplier": multiplier,
            "blocked_edges": arguments.get("blocked_edges"),
            "travel_mode": travel_mode,
        }
        matrix = await self._invoke(
            state,
            iteration,
            "get_travel_matrix",
            matrix_args,
            get_travel_matrix,
        )
        matrix = self._apply_traffic_delay(state, matrix, candidates)
        state.working_memory["travel_matrix"] = matrix
        state.working_memory["matrix_poi_ids"] = [
            candidate["poi_id"] for candidate in candidates
        ]
        state.working_memory["matrix_traffic_multiplier"] = multiplier
        state.working_memory["matrix_travel_mode"] = travel_mode
        return matrix

    def _solver_arguments(
        self,
        state: SessionState,
        arguments: dict[str, Any],
    ) -> dict[str, Any]:
        memory = state.working_memory
        origin = memory.get("origin")
        if origin is None:
            origin = arguments.get("origin")
        errands = memory.get("errands")
        if errands is None:
            errands = arguments.get("errands", [])
        travel_matrix = memory.get("travel_matrix")
        if travel_matrix is None:
            travel_matrix = arguments.get("travel_matrix", [])
        weather_windows = _weather_windows(state)
        if not weather_windows:
            weather_windows = arguments.get("weather_windows", [])
        departure_iso = memory.get("departure_iso")
        if departure_iso is None:
            departure_iso = arguments.get("departure_iso")
        deadline_iso = memory.get("deadline_iso")
        if deadline_iso is None:
            deadline_iso = arguments.get("deadline_iso")
        return {
            "origin": _dump(origin),
            "errands": _dump(errands),
            "candidate_pois": _candidate_list(state)
            or arguments.get("candidate_pois", []),
            "travel_matrix": travel_matrix,
            "weather_windows": weather_windows,
            "departure_iso": _dump(departure_iso),
            "deadline_iso": _dump(deadline_iso),
            "travel_mode": memory.get(
                "travel_mode",
                arguments.get("travel_mode", "bike"),
            ),
        }

    async def _call_solver(
        self,
        state: SessionState,
        iteration: int,
        arguments: dict[str, Any],
    ) -> dict[str, Any]:
        memory = state.working_memory
        if not memory.get("weather_windows"):
            await self._get_weather(
                state,
                iteration,
                {
                    "start_iso": _dump(memory["departure_iso"]),
                    "end_iso": _dump(memory["deadline_iso"]),
                },
            )
        if not _candidate_list(state) and arguments.get("candidate_pois"):
            for value in arguments["candidate_pois"]:
                candidate = _mapping(value)
                category = _category(str(candidate["category"]))
                memory.setdefault("candidate_pois", {}).setdefault(
                    category, []
                ).append(candidate)

        candidates = _candidate_list(state)
        candidate_ids = [candidate["poi_id"] for candidate in candidates]
        multiplier = float(memory.get("traffic_multiplier", 1.0))
        if (
            memory.get("travel_matrix") is None
            or memory.get("matrix_poi_ids") != candidate_ids
            or memory.get("matrix_traffic_multiplier") != multiplier
            or memory.get("matrix_travel_mode")
            != memory.get("travel_mode", "bike")
        ):
            await self._get_matrix(
                state,
                iteration,
                {"coordinates": self._coordinates_for_matrix(state)},
            )

        arguments = self._solver_arguments(state, arguments)
        state.plan = None
        result = await self._invoke(
            state,
            iteration,
            "verify_and_solve_itinerary",
            arguments,
            verify_and_solve_itinerary,
        )
        if result["status"] == "INFEASIBLE":
            state.working_memory["solver_conflicts"] = (
                state.working_memory.get("solver_conflicts", 0) + 1
            )
            reason = result.get("failure_reason", "")
            bottleneck = result.get("bottleneck_stop") or {}
            if "close" in reason.lower():
                category = _category(str(bottleneck.get("category", "")))
                if category:
                    state.working_memory["expand_radius_category"] = category
                    state.working_memory["recovery_action"] = (
                        f"expand {category} search after a solver conflict"
                    )
            else:
                state.working_memory["recovery_action"] = (
                    "search closer corridor branches before dropping optional errands"
                )
                category = _category(str(bottleneck.get("category", "")))
                if category:
                    state.working_memory["expand_radius_category"] = category
                if (
                    state.working_memory["solver_conflicts"] >= 2
                    and not state.working_memory.get("dropped_errands")
                ):
                    optional_errands = [
                        errand
                        for errand in state.working_memory.get("errands", [])
                        if errand.get("optional", False)
                    ]
                    if optional_errands:
                        dropped = min(
                            optional_errands,
                            key=lambda errand: int(errand.get("priority", 0)),
                        )
                        state.working_memory["errands"] = [
                            errand
                            for errand in state.working_memory["errands"]
                            if errand["item_id"] != dropped["item_id"]
                        ]
                        state.working_memory.setdefault("dropped_errands", []).append(
                            dropped
                        )
                        state.working_memory["healed"] = True
                        state.working_memory["recovery_action"] = (
                            f"dropped lowest-priority optional errand "
                            f"{dropped['item_id']} and re-solving"
                        )
                        retry_arguments = self._solver_arguments(
                            state,
                            arguments,
                        )
                        result = await self._invoke(
                            state,
                            iteration,
                            "verify_and_solve_itinerary",
                            retry_arguments,
                            verify_and_solve_itinerary,
                        )

        state.working_memory["last_solver_result"] = {
            "status": result.get("status"),
            "failure_reason": result.get("failure_reason"),
            "infeasible_reason": result.get("infeasible_reason"),
            "bottleneck_stop": result.get("bottleneck_stop"),
            "total_mins": result.get("total_mins"),
        }
        state.working_memory["solver_result"] = result
        return result

    def _route_coordinates(self, state: SessionState) -> list[dict[str, float]]:
        origin = _point(state.working_memory["origin"])
        solver_result = state.working_memory["solver_result"]
        coordinates = [origin]
        for stop in solver_result.get("ordered_stops", []):
            coordinates.append(_point(stop["poi"]))
        coordinates.append(origin)
        return coordinates

    def _coordinate_key(
        self,
        coordinates: Sequence[Mapping[str, float]],
    ) -> tuple[tuple[float, float], ...]:
        return tuple(
            (float(coordinate["lat"]), float(coordinate["lon"]))
            for coordinate in coordinates
        )

    def _record_route_details(
        self,
        state: SessionState,
        route_result: dict[str, Any],
    ) -> dict[str, Any]:
        geometry = route_result["route_geojson"]
        if (
            not isinstance(geometry, Mapping)
            or geometry.get("type") != "LineString"
            or not isinstance(geometry.get("coordinates"), list)
        ):
            raise RuntimeError("The route provider returned invalid GeoJSON.")
        state.working_memory["route_geometry"] = dict(geometry)
        traffic_delay_seconds = float(
            route_result.get("traffic_delay_seconds", 0.0)
        )
        leg_times = route_result.get("leg_travel_times_seconds")
        route_travel_time_seconds = route_result.get("travel_time_seconds")
        if (
            isinstance(leg_times, list)
            and all(
                isinstance(value, (int, float))
                and math.isfinite(float(value))
                and float(value) >= 0
                for value in leg_times
            )
        ):
            route_travel_time_seconds = sum(float(value) for value in leg_times)

        route_options: list[dict[str, Any]] = []
        distance_meters = route_result.get("distance_meters")
        if (
            route_travel_time_seconds is not None
            and distance_meters is not None
        ):
            route_options.append(
                {
                    "route_id": "primary",
                    "summary": "Fastest route",
                    "duration_mins": float(route_travel_time_seconds) / 60,
                    "traffic_delay_mins": traffic_delay_seconds / 60,
                    "distance_km": float(distance_meters) / 1000,
                    "polyline": dict(geometry),
                }
            )
        route_options.extend(
            route
            for route in route_result.get("alternative_routes", [])
            if route.get("route_id") != "primary"
        )
        state.working_memory["traffic_delay_seconds"] = traffic_delay_seconds
        state.working_memory["alternative_routes"] = route_options
        state.working_memory["route_travel_time_seconds"] = (
            route_travel_time_seconds
        )
        self._synchronize_route_schedule(
            state,
            route_travel_time_seconds,
            leg_times,
        )
        return dict(geometry)

    def _synchronize_route_schedule(
        self,
        state: SessionState,
        travel_time_seconds: Any,
        leg_times: Any,
    ) -> None:
        memory = state.working_memory
        result = memory.get("solver_result")
        if not isinstance(result, dict):
            return
        stops = result.get("ordered_stops")
        if not isinstance(stops, list):
            return

        parsed_legs: list[float] | None = None
        if isinstance(leg_times, list):
            try:
                values = [float(value) for value in leg_times]
            except (TypeError, ValueError):
                values = []
            if (
                len(values) == len(stops) + 1
                and all(math.isfinite(value) and value >= 0 for value in values)
            ):
                parsed_legs = values

        try:
            driving_seconds = (
                sum(parsed_legs)
                if parsed_legs is not None
                else float(travel_time_seconds)
            )
        except (TypeError, ValueError):
            return
        if not math.isfinite(driving_seconds) or driving_seconds < 0:
            return

        total_dwell_minutes = 0.0
        current_time = _parse_datetime(memory["departure_iso"])
        if parsed_legs is not None:
            for index, stop in enumerate(stops):
                travel_seconds = parsed_legs[index]
                arrival = current_time + timedelta(seconds=travel_seconds)
                try:
                    service_minutes = float(stop["service_minutes"])
                except (KeyError, TypeError, ValueError):
                    service_minutes = max(
                        0.0,
                        (
                            _parse_datetime(stop["departure_iso"])
                            - _parse_datetime(stop["arrival_iso"])
                        ).total_seconds()
                        / 60,
                    )
                departure = arrival + timedelta(minutes=service_minutes)
                stop["travel_time_minutes"] = travel_seconds / 60
                stop["arrival_iso"] = arrival.isoformat()
                stop["departure_iso"] = departure.isoformat()
                stop["service_minutes"] = service_minutes
                total_dwell_minutes += service_minutes
                current_time = departure
            finish_time = current_time + timedelta(seconds=parsed_legs[-1])
            result["return_leg_mins"] = parsed_legs[-1] / 60
        else:
            total_dwell_minutes = sum(
                max(
                    0.0,
                    (
                        _parse_datetime(stop["departure_iso"])
                        - _parse_datetime(stop["arrival_iso"])
                    ).total_seconds()
                    / 60,
                )
                for stop in stops
            )
            finish_time = current_time + timedelta(
                seconds=driving_seconds + total_dwell_minutes * 60
            )

        deadline = _parse_datetime(memory["deadline_iso"])
        if deadline.tzinfo is None and finish_time.tzinfo is not None:
            deadline = deadline.replace(tzinfo=finish_time.tzinfo)
        elif deadline.tzinfo is not None and finish_time.tzinfo is None:
            finish_time = finish_time.replace(tzinfo=deadline.tzinfo)
        deadline_buffer_minutes = (
            deadline - finish_time
        ).total_seconds() / 60
        result["total_mins"] = driving_seconds / 60 + total_dwell_minutes
        result["deadline_margin_mins"] = deadline_buffer_minutes
        result["deadline_buffer_mins"] = deadline_buffer_minutes
        memory["deadline_buffer_minutes"] = deadline_buffer_minutes

    async def _ensure_geometry(
        self,
        state: SessionState,
        iteration: int,
        result: dict[str, Any],
    ) -> None:
        coordinates = self._route_coordinates(state)
        if (
            state.working_memory.get("route_geometry") is not None
            and state.working_memory.get("route_geometry_coordinates")
            == self._coordinate_key(coordinates)
        ):
            return
        if not result.get("ordered_stops"):
            state.working_memory["route_geometry"] = {
                "type": "LineString",
                "coordinates": [],
            }
            state.working_memory["traffic_delay_seconds"] = 0.0
            state.working_memory["alternative_routes"] = []
            state.working_memory["route_geometry_coordinates"] = self._coordinate_key(
                coordinates
            )
            return
        route_result = await self._invoke(
            state,
            iteration,
            "fetch_route_geometry",
            {
                "ordered_coordinates": coordinates,
                "travel_mode": state.working_memory.get("travel_mode", "bike"),
                "departure_iso": state.working_memory.get("departure_iso"),
            },
            fetch_route_geometry,
        )
        self._record_route_details(state, route_result)
        state.working_memory["route_geometry_coordinates"] = self._coordinate_key(
            coordinates
        )

    def _build_plan(self, state: SessionState) -> ItineraryPlan:
        memory = state.working_memory
        result = memory["solver_result"]
        known_dropped = {
            errand.get("item_id")
            for errand in memory.get("dropped_errands", [])
        }
        for value in result.get("dropped_errands", []):
            errand = _mapping(value)
            if errand.get("item_id") not in known_dropped:
                memory.setdefault("dropped_errands", []).append(errand)
                known_dropped.add(errand.get("item_id"))
        if known_dropped:
            memory["errands"] = [
                errand
                for errand in memory.get("errands", [])
                if errand.get("item_id") not in known_dropped
            ]
            memory["healed"] = True
        dropped = [
            ErrandItem.model_validate(errand)
            for errand in memory.get("dropped_errands", [])
        ]
        if result.get("status") not in {"FEASIBLE", "DEGRADED"}:
            state.plan = ItineraryPlan(
                status="INFEASIBLE",
                total_duration_minutes=0,
                deadline_buffer_minutes=result.get(
                    "deadline_buffer_mins",
                    result.get("deadline_margin_mins"),
                ),
                dropped_items=dropped,
                advisory=result.get("infeasible_reason") or result.get("failure_reason"),
                origin=memory.get("origin"),
                departure_iso=memory.get("departure_iso"),
                deadline_iso=memory.get("deadline_iso"),
                errands=[
                    ErrandItem.model_validate(errand)
                    for errand in memory.get("errands", [])
                ],
                travel_mode=memory.get("travel_mode", "bike"),
            )
            return state.plan

        if dropped:
            status = "DEGRADED - 1 DROPPED"
        elif memory.get("healed"):
            status = "SELF-HEALED"
        else:
            status = "VERIFIED OPTIMAL"

        stops = [
            ScheduledStop(
                errand=ErrandItem.model_validate(stop["errand"]),
                poi=POICandidate.model_validate(stop["poi"]),
                arrival_iso=_parse_datetime(stop["arrival_iso"]),
                departure_iso=_parse_datetime(stop["departure_iso"]),
                travel_time_minutes=float(stop["travel_time_minutes"]),
            )
            for stop in result["ordered_stops"]
        ]
        rain_probability = float(result.get("max_rain_prob", 0))
        advisory = None
        if rain_probability >= RAIN_PRIORITY_THRESHOLD:
            advisory = (
                f"Rain probability peaks at {rain_probability:.0f}%; "
                "covered locations were prioritized."
            )
        state.plan = ItineraryPlan(
            status=status,
            stops=stops,
            total_duration_minutes=float(result["total_mins"]),
            deadline_buffer_minutes=result.get(
                "deadline_buffer_mins",
                result.get("deadline_margin_mins"),
            ),
            route_geometry=memory.get("route_geometry"),
            dropped_items=dropped,
            advisory=advisory,
            origin=memory.get("origin"),
            departure_iso=memory.get("departure_iso"),
            deadline_iso=memory.get("deadline_iso"),
            errands=[
                ErrandItem.model_validate(errand)
                for errand in memory.get("errands", [])
            ],
            travel_mode=memory.get("travel_mode", "bike"),
        )
        return state.plan

    async def _execute_tool(
        self,
        state: SessionState,
        iteration: int,
        name: str,
        arguments: dict[str, Any],
    ) -> Any:
        if name == "geocode_location":
            result = await self._invoke(
                state, iteration, name, arguments, geocode_location
            )
            if "lat" in result and "lon" in result:
                origin = {
                    "lat": result["lat"],
                    "lon": result["lon"],
                }
                state.working_memory["origin"] = origin
                return {
                    "tool_id": name,
                    "status": "ok",
                    "origin_id": "origin",
                    **origin,
                    "display_name": result.get("display_name"),
                }
            return {
                "tool_id": name,
                "status": "error",
                "origin_id": "origin",
                "error": result.get("error", "Location could not be geocoded."),
                "hint": result.get("hint"),
            }
        if name == "search_pois":
            return await self._search(state, iteration, arguments)
        if name == "get_weather_window":
            return await self._get_weather(state, iteration, arguments)
        if name == "get_travel_matrix":
            matrix = await self._get_matrix(state, iteration, arguments)
            candidate_ids = [
                candidate["poi_id"] for candidate in _candidate_list(state)
            ]
            return {
                "tool_id": name,
                "status": "ok",
                "matrix_id": f"matrix:{state.session_id[:8]}",
                "candidate_ids": candidate_ids,
                "shape": [
                    len(matrix),
                    len(matrix[0]) if matrix else 0,
                ],
            }
        if name == "verify_and_solve_itinerary":
            expected_matrix_id = f"matrix:{state.session_id[:8]}"
            if arguments.get("matrix_id") != expected_matrix_id:
                state.working_memory["travel_matrix"] = None
            solver_arguments = self._solver_arguments(state, arguments)
            result = await self._call_solver(
                state,
                iteration,
                solver_arguments,
            )
            ordered_poi_ids = [
                stop["poi"]["poi_id"]
                for stop in result.get("ordered_stops", [])
            ]
            return {
                "tool_id": name,
                "solver_id": f"solver:{state.session_id[:8]}",
                "status": result.get("status", "INFEASIBLE"),
                "route_id": (
                    f"route:{state.session_id[:8]}"
                    if result.get("status") in {"FEASIBLE", "DEGRADED"}
                    else None
                ),
                "candidate_ids": [
                    candidate["poi_id"] for candidate in _candidate_list(state)
                ],
                "dropped_errand_ids": [
                    errand.get("item_id")
                    for errand in result.get("dropped_errands", [])
                ],
                "ordered_poi_ids": ordered_poi_ids,
                "total_mins": result.get("total_mins"),
                "return_leg_mins": result.get("return_leg_mins"),
                "deadline_margin_mins": result.get("deadline_margin_mins"),
                "rain_exposure_score": result.get("rain_exposure_score"),
                "max_rain_prob": result.get("max_rain_prob"),
                "failure_reason": result.get("failure_reason"),
                "infeasible_reason": result.get("infeasible_reason"),
                "bottleneck_stop": result.get("bottleneck_stop"),
                "suggested_action": result.get("suggested_action"),
            }
        if name == "fetch_route_geometry":
            solver_result = state.working_memory.get("solver_result", {})
            route_id = f"route:{state.session_id[:8]}"
            if solver_result.get("status") not in {"FEASIBLE", "DEGRADED"}:
                return {
                    "tool_id": name,
                    "status": "blocked",
                    "route_id": route_id,
                    "reason": "A feasible solver result is required before routing.",
                }
            if not solver_result.get("ordered_stops"):
                geometry = {"type": "LineString", "coordinates": []}
                state.working_memory["route_geometry"] = geometry
                state.working_memory["traffic_delay_seconds"] = 0.0
                state.working_memory["alternative_routes"] = []
                state.working_memory["route_geometry_coordinates"] = (
                    self._coordinate_key([])
                )
                self._build_plan(state)
                return {
                    "tool_id": name,
                    "status": "ok",
                    "route_id": route_id,
                    "ordered_poi_ids": [],
                    "geometry_type": "LineString",
                    "coordinate_count": 0,
                    "traffic_delay_mins": 0.0,
                    "alternative_route_count": 0,
                }
            coordinates = self._route_coordinates(state)
            geometry_arguments = {
                "ordered_coordinates": coordinates,
                "travel_mode": state.working_memory.get("travel_mode", "bike"),
                "departure_iso": state.working_memory.get("departure_iso"),
            }
            geometry = state.working_memory.get("route_geometry")
            if (
                geometry is not None
                and state.working_memory.get("route_geometry_coordinates")
                == self._coordinate_key(coordinates)
            ):
                self._append_trace(
                    state,
                    iteration,
                    "TOOL_CALL",
                    "Reused route geometry already fetched for these coordinates.",
                    0.0,
                    name,
                    geometry_arguments,
                )
                self._append_trace(
                    state,
                    iteration,
                    "OBSERVE",
                    "Observed the cached GeoJSON route geometry.",
                    0.0,
                    name,
                    tool_result_summary=(
                        f"tool_id={name}; status=ok; route_id={route_id}; "
                        "geometry=cache"
                    ),
                )
                return {
                    "tool_id": name,
                    "status": "ok",
                    "route_id": route_id,
                    "ordered_poi_ids": [
                        stop["poi"]["poi_id"]
                        for stop in solver_result.get("ordered_stops", [])
                    ],
                    "geometry": "cached",
                }
            route_result = await self._invoke(
                state,
                iteration,
                name,
                geometry_arguments,
                fetch_route_geometry,
            )
            geometry = self._record_route_details(state, route_result)
            state.working_memory["route_geometry_coordinates"] = (
                self._coordinate_key(coordinates)
            )
            self._build_plan(state)
            return {
                "tool_id": name,
                "status": "ok",
                "route_id": route_id,
                "ordered_poi_ids": [
                    stop["poi"]["poi_id"]
                    for stop in solver_result.get("ordered_stops", [])
                ],
                "geometry_type": geometry.get("type"),
                "coordinate_count": len(geometry.get("coordinates", [])),
                "traffic_delay_mins": (
                    float(route_result.get("traffic_delay_seconds", 0.0)) / 60
                ),
                "alternative_route_count": len(
                    route_result.get("alternative_routes", [])
                ),
            }
        raise ValueError(f"Unknown tool requested by model: {name}")

    def _tool_call_cache_key(
        self,
        state: SessionState,
        name: str,
        arguments: dict[str, Any],
    ) -> str:
        memory = state.working_memory
        context: dict[str, Any] = {}
        if name == "search_pois":
            category = _category(str(arguments.get("category", "")))
            context = {
                "radius_meters": arguments.get(
                    "radius_meters",
                    memory.get("next_search_radius_by_category", {}).get(
                        category,
                        memory.get("radius_by_category", {}).get(
                            category,
                            round(
                                float(
                                    memory.get(
                                        "search_radius_km",
                                        DEFAULT_SEARCH_RADIUS_KM,
                                    )
                                )
                                * 1000
                            ),
                        ),
                    ),
                ),
                "closed_poi_ids": sorted(memory.get("closed_poi_ids", set())),
            }
        elif name == "get_weather_window":
            context = {"rain_surge_at": memory.get("rain_surge_at")}
        elif name == "get_travel_matrix":
            context = {
                "candidate_ids": [
                    candidate["poi_id"] for candidate in _candidate_list(state)
                ],
                "traffic_multiplier": memory.get("traffic_multiplier", 1.0),
                "travel_mode": memory.get("travel_mode", "bike"),
            }
        elif name == "verify_and_solve_itinerary":
            context = {
                "errands": memory.get("errands", []),
                "candidate_ids": [
                    candidate["poi_id"] for candidate in _candidate_list(state)
                ],
                "matrix_poi_ids": memory.get("matrix_poi_ids", []),
                "max_rain_probability": memory.get("max_rain_probability", 0.0),
                "travel_mode": memory.get("travel_mode", "bike"),
            }
        elif name == "fetch_route_geometry":
            context = {
                "ordered_poi_ids": [
                    stop["poi"]["poi_id"]
                    for stop in memory.get("solver_result", {}).get(
                        "ordered_stops", []
                    )
                ],
                "travel_mode": memory.get("travel_mode", "bike"),
            }
        return json.dumps(
            {
                "name": name,
                "arguments": _dump(arguments),
                "context": _dump(context),
            },
            sort_keys=True,
            separators=(",", ":"),
            ensure_ascii=True,
        )

    async def _execute_tool_once(
        self,
        state: SessionState,
        iteration: int,
        name: str,
        arguments: dict[str, Any],
    ) -> Any:
        memory = state.working_memory
        key = self._tool_call_cache_key(state, name, arguments)
        completed = memory.setdefault("tool_call_results", {})
        in_flight = memory.setdefault("tool_call_tasks", {})
        if key in completed:
            result = completed[key]
            self._append_trace(
                state,
                iteration,
                "REFLECT",
                f"Reused the result of the repeated {name} call.",
                tool_name=name,
                tool_args=arguments,
                tool_result_summary=f"status=duplicate_reused; {_summary(result)}",
            )
            return result

        task = in_flight.get(key)
        coalesced = task is not None
        if task is None:
            task = asyncio.create_task(
                self._execute_tool(state, iteration, name, arguments)
            )
            in_flight[key] = task
        try:
            result = await task
            completed[key] = result
            if coalesced:
                self._append_trace(
                    state,
                    iteration,
                    "REFLECT",
                    f"Coalesced the duplicate {name} call.",
                    tool_name=name,
                    tool_args=arguments,
                    tool_result_summary=(
                        f"status=duplicate_reused; {_summary(result)}"
                    ),
                )
            return result
        finally:
            if in_flight.get(key) is task:
                del in_flight[key]

    def _set_fallback_infeasible(
        self,
        state: SessionState,
        reason: str,
        suggested_action: str,
    ) -> None:
        memory = state.working_memory
        errand = next(iter(memory.get("errands", [])), {})
        result = {
            "status": "INFEASIBLE",
            "bottleneck_stop": {
                "item_id": errand.get("item_id"),
                "name": errand.get("name"),
                "category": errand.get("category"),
            },
            "failure_reason": reason,
            "suggested_action": suggested_action,
            "infeasible_reason": reason,
            "ordered_stops": [],
            "return_leg_mins": 0.0,
            "total_mins": 0.0,
            "deadline_margin_mins": 0.0,
            "rain_exposure_score": 0.0,
            "max_rain_prob": float(memory.get("max_rain_probability", 0.0)),
        }
        memory["solver_result"] = result
        memory["last_solver_result"] = {
            "status": result["status"],
            "failure_reason": reason,
            "infeasible_reason": reason,
            "bottleneck_stop": result["bottleneck_stop"],
            "total_mins": 0.0,
        }
        self._build_plan(state)

    def _fallback_solver_arguments(
        self,
        state: SessionState,
        travel_matrix: Sequence[Sequence[Any]],
    ) -> dict[str, Any]:
        memory = state.working_memory
        return {
            "origin": _dump(memory["origin"]),
            "errands": _dump(memory.get("errands", [])),
            "candidate_pois": _candidate_list(state),
            "travel_matrix": travel_matrix,
            "weather_windows": _dump(_weather_windows(state)),
            "departure_iso": _dump(memory["departure_iso"]),
            "deadline_iso": _dump(memory["deadline_iso"]),
            "travel_mode": memory.get("travel_mode", "bike"),
        }

    async def _fallback_finalize(
        self,
        state: SessionState,
        reason: str = (
            "Agent iteration limit reached; running deterministic route finalization."
        ),
    ) -> SessionState:
        iteration = max(self.max_iterations, state.iteration) + 1
        self._append_trace(
            state,
            iteration,
            "THINK",
            reason,
            0.0,
        )
        memory = state.working_memory

        if state.plan is None and memory.get("origin") is None:
            origin_query = memory.get("origin_query")
            if origin_query:
                result = await self._execute_tool_once(
                    state,
                    iteration,
                    "geocode_location",
                    {"query": str(origin_query)},
                )
                if result.get("status") != "ok":
                    self._set_fallback_infeasible(
                        state,
                        str(result.get("error", "The origin could not be geocoded.")),
                        str(result.get("hint", "Provide a more specific starting location.")),
                    )
            else:
                self._set_fallback_infeasible(
                    state,
                    "The origin is unavailable, so travel times cannot be calculated.",
                    "Geocode the starting location before solving the itinerary.",
                )

        if state.plan is None and memory.get("origin") is not None:
            errands_by_category: dict[str, list[dict[str, Any]]] = {}
            for errand in memory.get("errands", []):
                category = _category(str(errand.get("category", "")))
                if category:
                    errands_by_category.setdefault(category, []).append(errand)
            for category, category_errands in errands_by_category.items():
                metadata = memory.get("poi_search_metadata", {}).get(category, {})
                tag_value = re.sub(
                    r"[^a-z0-9]+",
                    "_",
                    category.casefold(),
                ).strip("_")
                tag_pairs = metadata.get("tag_pairs") or [
                    f"amenity={tag_value}",
                    f"shop={tag_value}",
                    f"office={tag_value}",
                ]
                specific_searches = list(metadata.get("specific_searches", []))
                if not specific_searches:
                    specific_searches = [
                        {
                            "item_id": errand["item_id"],
                            "search_query": errand.get("name", ""),
                        }
                        for errand in category_errands
                        if errand.get("is_specific_place")
                    ]
                for specific_search in specific_searches:
                    item_id = specific_search.get("item_id")
                    if any(
                        item_id in candidate.get("errand_item_ids", [])
                        for candidate in memory.get("candidate_pois", {}).get(
                            category,
                            [],
                        )
                    ):
                        continue
                    await self._search(
                        state,
                        iteration,
                        {
                            "category": category,
                            "tag_pairs": tag_pairs,
                            "search_query": specific_search.get("search_query", ""),
                            "is_specific_place": True,
                            "errand_item_id": item_id,
                        },
                    )

                generic_searches = list(metadata.get("generic_searches", []))
                if not generic_searches:
                    generic_searches = [
                        {
                            "search_query": errand.get("name", ""),
                        }
                        for errand in category_errands
                        if not errand.get("is_specific_place")
                    ]
                has_generic_candidates = any(
                    not candidate.get("errand_item_ids")
                    for candidate in memory.get("candidate_pois", {}).get(
                        category,
                        [],
                    )
                )
                if generic_searches and not has_generic_candidates:
                    await self._search(
                        state,
                        iteration,
                        {
                            "category": category,
                            "tag_pairs": tag_pairs,
                            "search_query": " ".join(
                                str(search.get("search_query", "")).strip()
                                for search in generic_searches
                                if str(search.get("search_query", "")).strip()
                            ),
                            "is_specific_place": False,
                        },
                    )

        candidates = _candidate_list(state)
        errands = memory.get("errands", [])
        if state.plan is None and not errands:
            result = await self._invoke(
                state,
                iteration,
                "verify_and_solve_itinerary",
                {
                    "origin": memory.get("origin"),
                    "errands": [],
                    "candidate_pois": candidates,
                    "travel_matrix": [],
                    "weather_windows": _dump(_weather_windows(state)),
                    "departure_iso": _dump(memory["departure_iso"]),
                    "deadline_iso": _dump(memory["deadline_iso"]),
                    "travel_mode": memory.get("travel_mode", "bike"),
                },
                verify_and_solve_itinerary,
            )
            memory["solver_result"] = result
            memory["last_solver_result"] = {
                "status": result.get("status"),
                "failure_reason": result.get("failure_reason"),
                "infeasible_reason": result.get("infeasible_reason"),
                "bottleneck_stop": result.get("bottleneck_stop"),
                "total_mins": result.get("total_mins"),
            }
            self._build_plan(state)
        elif state.plan is None and memory.get("origin") is None:
            self._set_fallback_infeasible(
                state,
                "The origin is unavailable, so travel times cannot be calculated.",
                "Geocode the starting location before solving the itinerary.",
            )

        if state.plan is None:
            if not _weather_windows(state):
                await self._get_weather(
                    state,
                    iteration,
                    {
                        "start_iso": _dump(memory["departure_iso"]),
                        "end_iso": _dump(memory["deadline_iso"]),
                    },
                )
            matrix = await self._get_matrix(state, iteration, {})
            solver_arguments = self._fallback_solver_arguments(state, matrix)
            result = await self._invoke(
                state,
                iteration,
                "verify_and_solve_itinerary",
                solver_arguments,
                verify_and_solve_itinerary,
            )
            optional_errands = [
                errand
                for errand in memory.get("errands", [])
                if errand.get("optional", False)
            ]
            if result.get("status") == "INFEASIBLE" and optional_errands:
                dropped = min(
                    optional_errands,
                    key=lambda errand: int(errand.get("priority", 0)),
                )
                memory["errands"] = [
                    errand
                    for errand in memory["errands"]
                    if errand["item_id"] != dropped["item_id"]
                ]
                memory.setdefault("dropped_errands", []).append(dropped)
                memory["healed"] = True
                memory["recovery_action"] = (
                    f"fallback dropped lowest-priority optional errand "
                    f"{dropped['item_id']}"
                )
                self._append_trace(
                    state,
                    iteration,
                    "REFLECT",
                    "The fallback solver found no feasible route with every errand.",
                    0.0,
                    tool_result_summary=(
                        f"solver_id=solver:{state.session_id[:8]}; "
                        f"status=INFEASIBLE; dropped_errand_id={dropped['item_id']}"
                    ),
                )
                solver_arguments = self._fallback_solver_arguments(state, matrix)
                result = await self._invoke(
                    state,
                    iteration,
                    "verify_and_solve_itinerary",
                    solver_arguments,
                    verify_and_solve_itinerary,
                )
            memory["solver_result"] = result
            memory["last_solver_result"] = {
                "status": result.get("status"),
                "failure_reason": result.get("failure_reason"),
                "infeasible_reason": result.get("infeasible_reason"),
                "bottleneck_stop": result.get("bottleneck_stop"),
                "total_mins": result.get("total_mins"),
            }
            if result.get("status") in {"FEASIBLE", "DEGRADED"}:
                await self._ensure_geometry(state, iteration, result)
            self._build_plan(state)

        if state.plan is None:
            self._set_fallback_infeasible(
                state,
                "The fallback finalizer could not construct a verified itinerary.",
                "Review the route inputs and retry planning.",
            )
        if state.plan is not None and not state.final_rationale:
            state.final_rationale = (
                "The deterministic finalizer completed constraint verification "
                "after the agent reached its iteration limit."
            )
        self._append_trace(
            state,
            iteration,
            "REFLECT",
            "Reviewed the deterministic finalization result.",
            0.0,
            tool_result_summary=(
                f"plan_status={state.plan.status if state.plan else 'missing'}; "
                f"stop_count={len(state.plan.stops) if state.plan else 0}"
            ),
        )
        self._append_trace(
            state,
            iteration,
            "FINALIZE",
            "Finalized the itinerary with the deterministic fallback.",
            0.0,
        )
        return state

    async def run(self, state: SessionState, task: str) -> SessionState:
        state.contents.append(
            types.Content(
                role="user",
                parts=[
                    types.Part(
                        text=(
                            f"{task}\n\nWorking memory:\n"
                            f"{json.dumps(_summary_data(state), ensure_ascii=True)}"
                        )
                    )
                ],
            )
        )

        for iteration in range(1, self.max_iterations + 1):
            state.iteration = iteration
            if iteration > 1:
                state.contents.append(
                    types.Content(
                        role="user",
                        parts=[
                            types.Part(
                                text=(
                                    "Current working memory:\n"
                                    f"{json.dumps(_summary_data(state), ensure_ascii=True)}"
                                )
                            )
                        ],
                    )
                )
            started = time.perf_counter()
            try:
                response = await _generate_content_with_resilience(
                    self.client,
                    self.model_name,
                    contents=state.contents,
                    config=types.GenerateContentConfig(
                        system_instruction=SYSTEM_INSTRUCTIONS,
                        tools=GENAI_TOOLS,
                    ),
                )
            except GeminiTransientError:
                return await self._fallback_finalize(
                    state,
                    "Gemini generation failed after retries; "
                    "running deterministic route finalization.",
                )
            model_latency = (time.perf_counter() - started) * 1000
            self._append_trace(
                state,
                iteration,
                "THINK",
                "Reviewed the current planning state and selected the next action.",
                model_latency,
            )
            candidate_content = (
                response.candidates[0].content
                if response.candidates
                else None
            )
            if candidate_content is not None:
                state.contents.append(candidate_content)

            function_calls = response.function_calls or []
            if not function_calls:
                rationale = response.text or ""
                self._append_trace(
                    state,
                    iteration,
                    "REFLECT",
                    "Reviewed the model response against the verified plan state.",
                    0.0,
                    tool_result_summary=rationale[:240] or "No response text.",
                )
                if state.plan is not None:
                    state.final_rationale = rationale or (
                        "The itinerary was solver-verified and its route geometry "
                        "was fetched."
                    )
                    self._append_trace(
                        state,
                        iteration,
                        "FINALIZE",
                        "Finalized the verified itinerary and recorded its recovery rationale.",
                        0.0,
                    )
                    return state
                state.contents.append(
                    types.Content(
                        role="user",
                        parts=[
                            types.Part(
                                text=(
                                    "Continue using the declared tools. A verified "
                                    "solver result and route geometry are required "
                                    "before finalizing."
                                )
                            )
                        ],
                    )
                )
                continue

            tool_calls = []
            for function_call in function_calls:
                function_name = function_call.name
                if not function_name:
                    raise ValueError("The model returned a function call without a name.")
                function_arguments = dict(function_call.args or {})
                tool_calls.append(
                    (function_call, function_name, function_arguments)
                )
            tool_results = await asyncio.gather(
                *(
                    self._execute_tool_once(
                        state,
                        iteration,
                        function_name,
                        function_arguments,
                    )
                    for _, function_name, function_arguments in tool_calls
                )
            )
            if (
                any(name == "get_weather_window" for _, name, _ in tool_calls)
                and any(name == "search_pois" for _, name, _ in tool_calls)
            ):
                self._prioritize_covered_candidates(state)
            for (function_call, function_name, _), result in zip(
                tool_calls, tool_results
            ):
                state.contents.append(
                    types.Content(
                        role="user",
                        parts=[
                            types.Part(
                                function_response=types.FunctionResponse(
                                    name=function_name,
                                    response={"result": _dump(result)},
                                    id=function_call.id,
                                )
                            )
                        ],
                    )
                )
                if (
                    function_name == "fetch_route_geometry"
                    and isinstance(result, Mapping)
                    and result.get("status") == "ok"
                    and state.plan is not None
                ):
                    state.final_rationale = (
                        response.text
                        or "The itinerary was solver-verified and its route geometry was fetched."
                    )
                    self._append_trace(
                        state,
                        iteration,
                        "REFLECT",
                        "Confirmed the verified route geometry and completed planning.",
                        0.0,
                        tool_result_summary=(
                            f"route_id={result.get('route_id')}; "
                            f"status={result.get('status')}; "
                            f"ordered_poi_ids={result.get('ordered_poi_ids', [])}"
                        ),
                    )
                    self._append_trace(
                        state,
                        iteration,
                        "FINALIZE",
                        "Finalized the verified itinerary after route geometry completed.",
                        0.0,
                    )
                    return state
            self._append_trace(
                state,
                iteration,
                "REFLECT",
                "Updated working memory from the completed tool calls.",
                0.0,
                tool_result_summary=_summary_data(state).__repr__()[:240],
            )
        return await self._fallback_finalize(state)


def _new_state(
    purpose: str,
    origin: Any | None,
    errands: Sequence[Any],
    departure_iso: Any,
    deadline_iso: Any,
    travel_mode: str,
    search_radius_km: float = DEFAULT_SEARCH_RADIUS_KM,
) -> SessionState:
    state = SessionState()
    state.working_memory.update(
        {
            "purpose": purpose,
            "origin": _point(origin) if origin is not None else None,
            "errands": [_mapping(errand) for errand in errands],
            "departure_iso": _parse_datetime(departure_iso),
            "deadline_iso": _parse_datetime(deadline_iso),
            "travel_mode": travel_mode,
            "search_radius_km": search_radius_km,
            "candidate_pois": {},
            "closed_poi_ids": set(),
            "dropped_errands": [],
        }
    )
    SESSIONS[state.session_id] = state
    return state


def _task_for_plan(state: SessionState) -> str:
    memory = state.working_memory
    origin_instruction = ""
    if memory.get("origin_query"):
        origin_instruction = (
            "First call geocode_location with this requested starting location: "
            f"{json.dumps(memory['origin_query'], ensure_ascii=True)}. "
            "Use the returned coordinates for all subsequent tools. "
        )
    return (
        f"{origin_instruction}Create a verified errand itinerary. Search for each "
        "specific named place and each generic errand category, inspect weather for "
        "the full schedule, fetch the travel "
        "matrix for the origin and candidate POIs, solve the constraints, and "
        "fetch route geometry before finalizing. Use the exact values in this "
        f"request: {json.dumps(_summary_data(state), ensure_ascii=True)}"
    )


def _parse_prompt_interpretation(text: str) -> PromptInterpretation:
    content = text.strip()
    if content.startswith("```"):
        lines = content.splitlines()
        if lines and lines[0].strip().casefold() in {"```", "```json"}:
            lines = lines[1:]
        if lines and lines[-1].strip() == "```":
            lines = lines[:-1]
        content = "\n".join(lines).strip()
    if not content:
        raise ValueError("The route request could not be interpreted.")
    try:
        value = json.loads(content)
    except json.JSONDecodeError as exc:
        raise ValueError(
            "The route request returned invalid JSON and could not be interpreted."
        ) from exc
    return PromptInterpretation.model_validate(value)


def _fallback_parse_prompt(
    prompt: str,
    time_budget_minutes: float,
) -> PromptInterpretation:
    action_pattern = (
        r"(?:pick\s+up|purchase|buy|drop(?:\s+off)?|deliver|send|post|"
        r"visit|go\s+to|stop\s+by|collect|grab|get|take)\b"
    )
    origin_pattern = (
        rf"\b(?:start(?:ing)?|begin(?:ning)?|depart(?:ing)?|leave|leaving)"
        rf"\s+(?:at|from|in)\s+(.+?)"
        rf"(?=\s*(?:[.!?;:]|,?\s+(?:(?:and|then)\s+)?"
        rf"{action_pattern}|$))"
    )
    origin_match = re.search(origin_pattern, prompt, re.IGNORECASE)
    if origin_match is None:
        origin_match = re.match(
            rf"\s*from\s+(.+?)"
            rf"(?=\s*(?:[.!?;:]|,?\s+(?:(?:and|then)\s+)?"
            rf"{action_pattern}|$))",
            prompt,
            re.IGNORECASE,
        )
    if origin_match is None:
        raise ValueError(
            "The route request needs a starting location, such as 'Start at ...'."
        )

    origin_query = origin_match.group(1).strip(" \t,.;:!?")
    task_text = prompt[origin_match.end():].strip(" \t,.;:!?")
    if not task_text:
        task_text = prompt[:origin_match.start()].strip(" \t,.;:!?")
    task_text = re.sub(
        r"\b(?:before|by)\s+(?:returning|getting back|you return|the deadline)\b.*$",
        "",
        task_text,
        flags=re.IGNORECASE,
    )
    task_text = re.sub(
        r"\b(?:return(?:ing)?|head(?:ing)? back)\s+(?:to\s+)?"
        r"(?:home|the start(?:ing point)?|the origin)\b.*$",
        "",
        task_text,
        flags=re.IGNORECASE,
    )
    task_text = EXPLICIT_DISTANCE_PATTERN.sub("", task_text)
    task_text = task_text.strip(" \t,.;:!?")
    task_text = re.sub(
        r"\bwithin\s*$",
        "",
        task_text,
        flags=re.IGNORECASE,
    ).strip(" \t,.;:!?")
    if ":" in task_text:
        task_text = task_text.rsplit(":", 1)[-1]

    errand_segments = [
        segment.strip(" \t,.;:!?")
        for segment in re.split(
            r"[,;]|\b(?:and then|then|and|also)\b",
            task_text,
            flags=re.IGNORECASE,
        )
    ]
    parsed_errands: list[dict[str, Any]] = []
    for segment in errand_segments:
        cleaned = re.sub(
            r"^(?:(?:please|also|then|and)\s+)*"
            r"(?:i\s+(?:need|want)\s+to\s+)?",
            "",
            segment,
            flags=re.IGNORECASE,
        )
        cleaned = re.sub(
            rf"^{action_pattern}\s+",
            "",
            cleaned,
            flags=re.IGNORECASE,
        )
        cleaned = re.sub(r"^(?:a|an|the)\s+", "", cleaned, flags=re.IGNORECASE)
        cleaned = re.sub(
            r"\b(?:optional|if\s+time|if\s+possible)\b",
            "",
            cleaned,
            flags=re.IGNORECASE,
        ).strip()
        if not cleaned or cleaned.casefold() in {"errands", "some errands"}:
            continue
        place_match = re.search(
            r"\b(?:at|to|from)\s+(?:(?:a|an|the)\s+)?(.+)$",
            cleaned,
            flags=re.IGNORECASE,
        )
        target = (
            place_match.group(1).strip(" \t,.;:!?")
            if place_match is not None
            else cleaned
        )
        target = re.sub(r"\s+", " ", target).strip()
        tag_value = re.sub(r"[^a-z0-9]+", "_", target.casefold()).strip("_")[:80]
        if not tag_value:
            continue
        target_words = target.split()
        is_specific_place = len(target_words) > 1 and any(
            word[:1].isupper() for word in target_words[1:]
        )
        parsed_errands.append(
            {
                "name": cleaned,
                "category": target.casefold(),
                "tag_pairs": [
                    f"amenity={tag_value}",
                    f"shop={tag_value}",
                    f"office={tag_value}",
                ],
                "search_query": target,
                "is_specific_place": is_specific_place,
                "optional": bool(
                    re.search(
                        r"\b(?:optional|if\s+time|if\s+possible)\b",
                        segment,
                        flags=re.IGNORECASE,
                    )
                ),
            }
        )

    if not parsed_errands:
        raise ValueError("The route request does not contain any identifiable errands.")

    for index, errand in enumerate(parsed_errands):
        errand["priority"] = (
            0 if errand["optional"] else len(parsed_errands) - index
        )

    radius = _explicit_search_radius_km(prompt)
    if radius is None:
        radius = _default_search_radius_km(time_budget_minutes)
    return PromptInterpretation(
        origin_query=origin_query,
        errands=parsed_errands,
        search_radius_km=max(radius, 0.5),
    )


def _time_budget_minutes(start_time: Any, end_time: Any) -> float:
    return max(
        0.0,
        (_parse_datetime(end_time) - _parse_datetime(start_time)).total_seconds()
        / 60,
    )


def _default_search_radius_km(time_budget_minutes: float) -> float:
    return 5.0 if time_budget_minutes >= 90 else DEFAULT_SEARCH_RADIUS_KM


def _expanded_search_radii(initial_radius_meters: int) -> tuple[int, int]:
    return (
        round(initial_radius_meters * 2),
        round(initial_radius_meters * 2.6),
    )


def _explicit_search_radius_km(prompt: str) -> float | None:
    match = EXPLICIT_DISTANCE_PATTERN.search(prompt)
    if match is None:
        return None
    distance = float(match.group(1))
    unit = match.group(2).casefold()
    if unit.startswith("mi"):
        return distance * 1.609344
    if unit.startswith("m"):
        return distance / 1000
    return distance


def _google_maps_url(plan: ItineraryPlan) -> str | None:
    if plan.origin is None:
        return None
    origin = f"{plan.origin.lat},{plan.origin.lon}"
    waypoints = "|".join(
        f"{stop.poi.lat},{stop.poi.lon}" for stop in plan.stops
    )
    mode = plan.travel_mode.strip().lower().replace("-", "_").replace(" ", "_")
    travel_mode = (
        "two-wheeler"
        if mode in {"bike", "two_wheeler", "motorcycle"}
        else "driving"
    )
    return (
        "https://www.google.com/maps/dir/?api=1"
        f"&origin={origin}&destination={origin}"
        f"&waypoints={waypoints}&travelmode={travel_mode}"
    )


async def _interpret_plan_prompt(
    prompt: str,
    client: Any,
    time_budget_minutes: float,
) -> tuple[PromptInterpretation, float]:
    started = time.perf_counter()
    try:
        response = await _generate_content_with_resilience(
            client,
            MODEL_NAME,
            contents=(
                f"User request:\n{prompt}\n\n"
                f"Available time budget: {time_budget_minutes:.1f} minutes."
            ),
            config=types.GenerateContentConfig(
                system_instruction=(
                    "Convert the user's route request into its starting location and "
                    "ordered errands. Do not invent errands or locations. For every "
                    "errand, provide a concise category, two or three standard global "
                    "OpenStreetMap key=value tag_pairs, and a concise search_query "
                    "made from relevant terms. Infer tags from the requested task; "
                    "do not use fixed category dictionaries or regional brand names. "
                    "For every errand, return is_specific_place as a boolean. Set "
                    "it true for an explicitly named venue or landmark and false "
                    "for a generic service or category. For true, keep the exact "
                    "venue or landmark in search_query. "
                    "Also return search_radius_km. Use an explicit distance in the "
                    "request as the radius when present. Otherwise infer the radius "
                    "from the requested area and the supplied time budget: nearby "
                    "errands usually need 2.0 to 3.5 km, while cross-town or corridor "
                    "requests and budgets of at least 90 minutes usually need 5.0 to "
                    "10.0 km. "
                    "Preserve task names. "
                    "Mark an errand optional only when the user explicitly makes it "
                    "optional. Set higher priority numbers for more urgent errands."
                ),
                response_mime_type="application/json",
                response_schema=PromptInterpretation,
                temperature=0,
            ),
        )
    except GeminiTransientError:
        interpretation = _fallback_parse_prompt(prompt, time_budget_minutes)
        return interpretation, (time.perf_counter() - started) * 1000

    latency_ms = (time.perf_counter() - started) * 1000
    if isinstance(response.parsed, PromptInterpretation):
        return response.parsed, latency_ms
    if response.parsed is not None:
        return PromptInterpretation.model_validate(response.parsed), latency_ms
    return _parse_prompt_interpretation(response.text or ""), latency_ms


async def run_initial_plan(req: PlanRequest) -> PlanResponse:
    runner = ReActAgentRunner()
    origin = req.origin
    errands = req.errands
    origin_query: str | None = None
    interpretation_latency: float | None = None
    poi_search_metadata: dict[str, dict[str, Any]] = {}
    time_budget_minutes = _time_budget_minutes(req.start_time, req.end_time)
    search_radius_km = req.search_radius_km
    explicit_search_radius_km = (
        _explicit_search_radius_km(req.prompt)
        if req.prompt is not None
        else None
    )
    search_radius_explicit = (
        req.search_radius_km is not None
        or explicit_search_radius_km is not None
    )
    if req.prompt is not None:
        interpretation, interpretation_latency = await _interpret_plan_prompt(
            req.prompt.strip(),
            runner.client,
            time_budget_minutes,
        )
        search_radius_km = (
            req.search_radius_km
            or explicit_search_radius_km
            or interpretation.search_radius_km
        )
        origin_query = interpretation.origin_query.strip()
        if not origin_query:
            raise ValueError("The route request must include a starting location.")
        origin = None
        errands = []
        for item in interpretation.errands:
            category = _category(item.category)
            errand = ErrandItem(
                item_id=str(uuid.uuid4()),
                name=item.name.strip(),
                category=category,
                priority=item.priority,
                optional=item.optional,
                is_specific_place=item.is_specific_place,
            )
            errands.append(errand)
            metadata = poi_search_metadata.setdefault(
                category,
                {
                    "tag_pairs": [],
                    "search_queries": [],
                    "specific_searches": [],
                    "generic_searches": [],
                    "is_specific_place": False,
                },
            )
            for tag_pair in item.tag_pairs:
                if tag_pair not in metadata["tag_pairs"]:
                    metadata["tag_pairs"].append(tag_pair)
            if item.search_query.strip() not in metadata["search_queries"]:
                metadata["search_queries"].append(item.search_query.strip())
            search_metadata_item = {
                "item_id": errand.item_id,
                "search_query": item.search_query.strip(),
            }
            if item.is_specific_place:
                metadata["is_specific_place"] = True
                metadata["specific_searches"].append(search_metadata_item)
            else:
                metadata["generic_searches"].append(search_metadata_item)
        for metadata in poi_search_metadata.values():
            metadata["tag_pairs"] = metadata["tag_pairs"][:12]
            metadata["search_query"] = " ".join(metadata["search_queries"])
            metadata["generic_search_query"] = " ".join(
                search["search_query"]
                for search in metadata["generic_searches"]
            )
            metadata.pop("search_queries")
    if search_radius_km is None:
        search_radius_km = _default_search_radius_km(time_budget_minutes)
    if (origin is None and origin_query is None) or errands is None:
        raise ValueError("A starting location and errands are required.")
    state = _new_state(
        "initial_plan",
        origin,
        errands,
        req.start_time,
        req.end_time,
        req.travel_mode,
        search_radius_km,
    )
    state.working_memory["search_radius_explicit"] = search_radius_explicit
    if poi_search_metadata:
        state.working_memory["poi_search_metadata"] = poi_search_metadata
    if origin_query is not None:
        state.working_memory["origin_query"] = origin_query
        state.trace.append(
            TraceStep(
                iteration=0,
                phase="THINK",
                thought="Interpreted the natural-language route request.",
                tool_name=None,
                tool_args=None,
                tool_result_summary=(
                    f"Starting location identified and {len(errands)} errands extracted."
                ),
                latency_ms=interpretation_latency,
            )
        )
    await runner.run(state, _task_for_plan(state))
    if state.plan is None:
        raise RuntimeError("The agent completed without a plan.")
    rationale = state.final_rationale.strip()
    if not rationale:
        rationale = (
            "The request was evaluated against the available location, opening-hours, "
            "weather, travel, and deadline constraints."
        )
    return PlanResponse(
        plan=state.plan,
        trace=state.trace,
        session_id=state.session_id,
        agent_rationale=rationale,
        search_radius_km=float(state.working_memory["search_radius_km"]),
        traffic_delay_mins=float(
            state.working_memory.get("traffic_delay_seconds", 0.0)
        )
        / 60,
        alternative_routes=[
            AlternativeRoute.model_validate(route)
            for route in state.working_memory.get("alternative_routes", [])
        ],
        google_maps_url=_google_maps_url(state.plan),
    )


def _recovery_inputs(req: DisruptRequest) -> tuple[Any, list[Any], datetime, datetime, str]:
    previous_plan = req.plan
    origin = req.origin or previous_plan.origin
    if origin is None:
        raise ValueError(
            "An origin is required for recovery; supply it in the request or saved plan."
        )

    errands = req.errands or previous_plan.errands
    if not errands:
        errands = list({stop.errand.item_id: stop.errand for stop in previous_plan.stops}.values())
    departure = req.departure_iso or previous_plan.departure_iso
    if departure is None and previous_plan.stops:
        first_stop = min(previous_plan.stops, key=lambda stop: stop.arrival_iso)
        departure = first_stop.arrival_iso - timedelta(
            minutes=first_stop.travel_time_minutes
        )
    if departure is None:
        raise ValueError(
            "A departure time is required for recovery; supply it in the request or saved plan."
        )

    deadline = req.deadline_iso or previous_plan.deadline_iso
    if deadline is None:
        raise ValueError(
            "A deadline is required for recovery; supply it in the request or saved plan."
        )
    return (
        origin,
        list(errands),
        _parse_datetime(departure),
        _parse_datetime(deadline),
        req.travel_mode or previous_plan.travel_mode,
    )


def _candidate_from_stop(stop: ScheduledStop) -> dict[str, Any]:
    return stop.poi.model_dump(mode="json")


def _seed_recovery_candidates(state: SessionState, req: DisruptRequest) -> None:
    previous_plan = req.plan
    closed_poi_id = req.poi_id
    if req.disruption_type == "store_closed" and closed_poi_id is None:
        departure = _parse_datetime(state.working_memory["departure_iso"])
        upcoming = [
            stop for stop in previous_plan.stops
            if _parse_datetime(stop.arrival_iso) >= departure
        ]
        selected = min(
            upcoming or previous_plan.stops,
            key=lambda stop: stop.arrival_iso,
            default=None,
        )
        if selected is not None:
            closed_poi_id = selected.poi.poi_id
    state.working_memory["closed_poi_ids"] = (
        {closed_poi_id} if closed_poi_id else set()
    )

    groups: dict[str, list[dict[str, Any]]] = {}
    for stop in previous_plan.stops:
        candidate = _candidate_from_stop(stop)
        if candidate["poi_id"] == closed_poi_id:
            candidate["closed_override"] = True
        else:
            groups.setdefault(_category(candidate["category"]), []).append(candidate)
    state.working_memory["candidate_pois"] = groups

    if req.disruption_type == "rain_surge":
        state.working_memory["rain_surge_at"] = (
            _parse_datetime(state.working_memory["departure_iso"])
            + timedelta(minutes=RAIN_SURGE_DURATION_MINUTES)
        )
        state.working_memory["rain_surge_probability"] = RAIN_SURGE_PROBABILITY
    elif req.disruption_type == "traffic_delay":
        state.working_memory["traffic_multiplier"] = DEFAULT_TRAFFIC_MULTIPLIER
        state.working_memory["traffic_delay_minutes"] = (
            DEFAULT_TRAFFIC_DELAY_MINUTES
        )


def _diff_summary(
    previous_plan: ItineraryPlan,
    updated_plan: ItineraryPlan,
) -> DiffSummary:
    previous_by_item = {
        stop.errand.item_id: stop.poi.poi_id for stop in previous_plan.stops
    }
    updated_by_item = {
        stop.errand.item_id: stop.poi.poi_id for stop in updated_plan.stops
    }
    previous_pois = set(previous_by_item.values())
    updated_pois = set(updated_by_item.values())
    added = sorted(updated_pois - previous_pois)
    removed = sorted(previous_pois - updated_pois)
    changed = sorted(
        f"{item_id}: {old_poi} -> {updated_by_item[item_id]}"
        for item_id, old_poi in previous_by_item.items()
        if item_id in updated_by_item and updated_by_item[item_id] != old_poi
    )
    summary = (
        f"Added {len(added)} stop(s), removed {len(removed)} stop(s), "
        f"and changed {len(changed)} errand assignment(s)."
    )
    return DiffSummary(
        added_stops=added,
        removed_stops=removed,
        changed_stops=changed,
        summary=summary,
    )


async def run_disruption_recovery(req: DisruptRequest) -> DisruptResponse:
    origin, errands, departure, deadline, travel_mode = _recovery_inputs(req)
    state = _new_state(
        "disruption",
        origin,
        errands,
        departure,
        deadline,
        travel_mode,
        _default_search_radius_km(
            _time_budget_minutes(departure, deadline)
        ),
    )
    if req.session_id and req.session_id in SESSIONS:
        SESSIONS.pop(state.session_id, None)
        state.session_id = req.session_id
        SESSIONS[state.session_id] = state
    state.working_memory["previous_plan"] = req.plan
    state.working_memory["disruption_type"] = req.disruption_type
    state.working_memory["healed"] = True
    _seed_recovery_candidates(state, req)
    runner = ReActAgentRunner()
    task = (
        f"Recover the itinerary after the {req.disruption_type} disruption. "
        "Preserve every required errand, search alternatives, update weather "
        "or traffic data for this disruption, re-solve all constraints, and "
        "fetch route geometry before finalizing. "
        f"Previous plan: {json.dumps(_dump(req.plan), ensure_ascii=True)}. "
        f"Working memory: {json.dumps(_summary_data(state), ensure_ascii=True)}"
    )
    await runner.run(state, task)
    if state.plan is None:
        raise RuntimeError("The recovery agent completed without an updated plan.")

    rationale = state.final_rationale.strip()
    if not rationale:
        rationale = str(
            state.working_memory.get("recovery_action")
            or "Re-verified the itinerary against the disruption."
        )
    return DisruptResponse(
        previous_plan=req.plan,
        updated_plan=state.plan,
        recovery_trace=state.trace,
        diff_summary=_diff_summary(req.plan, state.plan),
        agent_rationale=rationale,
    )

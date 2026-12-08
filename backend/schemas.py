from __future__ import annotations

from datetime import datetime
from typing import Any, Literal

from pydantic import BaseModel, Field, model_validator


class Coordinate(BaseModel):
    lat: float = Field(ge=-90, le=90)
    lon: float = Field(ge=-180, le=180)


class ErrandItem(BaseModel):
    item_id: str
    name: str
    category: str
    priority: int = 0
    optional: bool = False
    is_specific_place: bool = False


class POICandidate(BaseModel):
    poi_id: str
    name: str
    category: str
    lat: float
    lon: float
    distance_m: float
    open_time: str
    close_time: str
    exposure: Literal["covered", "outdoor"]
    closed_override: bool


class WeatherWindow(BaseModel):
    start_iso: datetime
    end_iso: datetime
    precipitation_probability: float = Field(ge=0, le=100)
    precipitation_mm: float = Field(ge=0)


class ScheduledStop(BaseModel):
    errand: ErrandItem
    poi: POICandidate
    arrival_iso: datetime
    departure_iso: datetime
    travel_time_minutes: float = Field(ge=0)


class ItineraryPlan(BaseModel):
    status: Literal[
        "VERIFIED OPTIMAL",
        "SELF-HEALED",
        "DEGRADED - 1 DROPPED",
        "INFEASIBLE",
    ]
    stops: list[ScheduledStop] = Field(default_factory=list)
    total_duration_minutes: float = Field(ge=0)
    deadline_buffer_minutes: float | None = None
    route_geometry: dict[str, Any] | None = None
    dropped_items: list[ErrandItem] = Field(default_factory=list)
    advisory: str | None = None
    origin: Coordinate | None = None
    departure_iso: datetime | None = None
    deadline_iso: datetime | None = None
    errands: list[ErrandItem] = Field(default_factory=list)
    travel_mode: str = "bike"


class TraceStep(BaseModel):
    iteration: int = Field(ge=0)
    phase: Literal["THINK", "TOOL_CALL", "OBSERVE", "REFLECT", "FINALIZE"]
    thought: str
    tool_name: str | None = None
    tool_args: dict[str, Any] | None = None
    tool_result_summary: str | None = None
    latency_ms: float | None = Field(default=None, ge=0)


class PlanRequest(BaseModel):
    origin: Coordinate | None = None
    errands: list[ErrandItem] | None = None
    prompt: str | None = Field(default=None, min_length=1)
    start_time: datetime
    end_time: datetime
    travel_mode: str = "bike"
    search_radius_km: float | None = Field(
        default=None,
        ge=0.5,
        le=50,
        allow_inf_nan=False,
    )

    @model_validator(mode="after")
    def validate_request_source(self) -> PlanRequest:
        if self.prompt is not None:
            if not self.prompt.strip():
                raise ValueError("prompt must not be empty.")
            if self.origin is not None or self.errands is not None:
                raise ValueError(
                    "Provide either prompt or structured origin and errands."
                )
        elif self.origin is None or self.errands is None:
            raise ValueError(
                "Provide either prompt or structured origin and errands."
            )
        return self


class AlternativeRoute(BaseModel):
    route_id: str
    summary: str
    duration_mins: float = Field(ge=0)
    traffic_delay_mins: float = Field(ge=0)
    distance_km: float = Field(ge=0)
    polyline: dict[str, Any]


class PlanResponse(BaseModel):
    plan: ItineraryPlan
    trace: list[TraceStep] = Field(default_factory=list)
    session_id: str
    agent_rationale: str
    search_radius_km: float
    traffic_delay_mins: float = Field(ge=0)
    alternative_routes: list[AlternativeRoute] = Field(default_factory=list)
    google_maps_url: str | None = None


class DisruptRequest(BaseModel):
    plan: ItineraryPlan
    disruption_type: Literal["rain_surge", "store_closed", "traffic_delay"]
    session_id: str | None = None
    poi_id: str | None = None
    delay_minutes: float | None = Field(default=None, gt=0)
    origin: Coordinate | None = None
    errands: list[ErrandItem] | None = None
    departure_iso: datetime | None = None
    deadline_iso: datetime | None = None
    travel_mode: str | None = None


class DiffSummary(BaseModel):
    added_stops: list[str] = Field(default_factory=list)
    removed_stops: list[str] = Field(default_factory=list)
    changed_stops: list[str] = Field(default_factory=list)
    summary: str


class DisruptResponse(BaseModel):
    previous_plan: ItineraryPlan
    updated_plan: ItineraryPlan
    recovery_trace: list[TraceStep] = Field(default_factory=list)
    diff_summary: DiffSummary
    agent_rationale: str

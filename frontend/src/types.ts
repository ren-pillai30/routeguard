export interface Coordinate {
  lat: number
  lon: number
}

export interface ErrandItem {
  item_id: string
  name: string
  category: string
  priority?: number
  optional?: boolean
  is_specific_place?: boolean
}

export interface POICandidate {
  poi_id: string
  name: string
  category: string
  lat: number
  lon: number
  distance_m: number
  open_time: string
  close_time: string
  exposure: 'covered' | 'outdoor'
  closed_override: boolean
}

export interface WeatherWindow {
  start_iso: string
  end_iso: string
  precipitation_probability: number
  precipitation_mm: number
}

export interface ScheduledStop {
  errand: ErrandItem
  poi: POICandidate
  arrival_iso: string
  departure_iso: string
  travel_time_minutes: number
}

export interface ItineraryPlan {
  status:
    | 'VERIFIED OPTIMAL'
    | 'SELF-HEALED'
    | 'DEGRADED - 1 DROPPED'
    | 'INFEASIBLE'
  stops: ScheduledStop[]
  total_duration_minutes: number
  deadline_buffer_minutes: number | null
  route_geometry: Record<string, unknown> | null
  dropped_items: ErrandItem[]
  advisory: string | null
  origin: Coordinate | null
  departure_iso: string | null
  deadline_iso: string | null
  errands: ErrandItem[]
  travel_mode: string
}

export interface TraceStep {
  iteration: number
  phase: 'THINK' | 'TOOL_CALL' | 'OBSERVE' | 'REFLECT' | 'FINALIZE'
  thought: string
  tool_name: string | null
  tool_args: Record<string, unknown> | null
  tool_result_summary: string | null
  latency_ms: number | null
}

interface PlanRequestSchedule {
  start_time: string
  end_time: string
  travel_mode?: string
  search_radius_km?: number
}

export type PlanRequest = PlanRequestSchedule &
  (
    | {
        prompt: string
        origin?: never
        errands?: never
      }
    | {
        prompt?: never
        origin: Coordinate
        errands: ErrandItem[]
      }
  )

export interface PlanResponse {
  plan: ItineraryPlan
  trace: TraceStep[]
  session_id: string
  agent_rationale: string
  search_radius_km: number
  traffic_delay_mins: number
  alternative_routes: AlternativeRoute[]
  google_maps_url: string | null
}

export interface AlternativeRoute {
  route_id: string
  summary: string
  duration_mins: number
  traffic_delay_mins: number
  distance_km: number
  polyline: Record<string, unknown>
}

export interface DisruptRequest {
  plan: ItineraryPlan
  disruption_type: 'rain_surge' | 'store_closed' | 'traffic_delay'
  session_id?: string | null
  poi_id?: string | null
  delay_minutes?: number | null
  origin?: Coordinate | null
  errands?: ErrandItem[] | null
  departure_iso?: string | null
  deadline_iso?: string | null
  travel_mode?: string | null
}

export interface DiffSummary {
  added_stops: string[]
  removed_stops: string[]
  changed_stops: string[]
  summary: string
}

export interface DisruptResponse {
  previous_plan: ItineraryPlan
  updated_plan: ItineraryPlan
  recovery_trace: TraceStep[]
  diff_summary: DiffSummary
  agent_rationale: string
}

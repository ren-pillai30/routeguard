import { useEffect, useMemo, type ReactNode } from 'react'
import {
  CircleMarker,
  GeoJSON,
  MapContainer,
  Marker,
  Popup,
  TileLayer,
  useMap,
} from 'react-leaflet'
import L, { type LatLngExpression } from 'leaflet'
import type { GeoJsonObject, LineString } from 'geojson'
import { CloudRain, Clock3, Timer } from 'lucide-react'

import type {
  AlternativeRoute,
  Coordinate,
  ItineraryPlan,
  POICandidate,
  ScheduledStop,
} from '../types'

interface InvalidatedPOI extends POICandidate {
  reason?: string | null
}

interface MapCanvasPlan extends ItineraryPlan {
  route_geojson?: unknown
  deadline_margin_mins?: number | null
  max_rain_prob?: number | null
  evaluated_pois?: POICandidate[]
  invalidated_pois?: InvalidatedPOI[]
}

export interface MapCanvasProps {
  activePlan: MapCanvasPlan | null
  previousPlan?: MapCanvasPlan | null
  evaluatedPois?: POICandidate[]
  invalidatedPois?: InvalidatedPOI[]
  deadlineBufferMinutes?: number | null
  maxRainRiskPercent?: number | null
  alternativeRoutes?: AlternativeRoute[]
  selectedAlternativeRouteId?: string | null
  onSelectAlternativeRoute?: (routeId: string) => void
}

const TILE_URL = 'https://tile.openstreetmap.org/{z}/{x}/{y}.png'
const TILE_ATTRIBUTION = '&copy; OpenStreetMap contributors'
const GLOBAL_OVERVIEW: LatLngExpression = [20, 0]

const statusStyles: Record<string, string> = {
  'VERIFIED OPTIMAL':
    'border-emerald-500/30 bg-emerald-500/10 text-emerald-300',
  'SELF-HEALED': 'border-cyan-400/30 bg-cyan-400/10 text-cyan-200',
  'DEGRADED - 1 DROPPED':
    'border-amber-400/30 bg-amber-400/10 text-amber-200',
  INFEASIBLE: 'border-rose-500/30 bg-rose-500/10 text-rose-300',
}

function isRecord(value: unknown): value is Record<string, unknown> {
  return typeof value === 'object' && value !== null
}

function toLineString(value: unknown): LineString | null {
  if (!isRecord(value) || value.type !== 'LineString') {
    return null
  }
  if (!Array.isArray(value.coordinates)) {
    return null
  }
  const coordinates: LineString['coordinates'] = []
  for (const valuePosition of value.coordinates) {
    if (!Array.isArray(valuePosition) || valuePosition.length < 2) {
      return null
    }
    const position: number[] = []
    for (const coordinate of valuePosition) {
      if (typeof coordinate !== 'number' || !Number.isFinite(coordinate)) {
        return null
      }
      position.push(coordinate)
    }
    coordinates.push(position)
  }
  if (coordinates.length < 2) {
    return null
  }
  return {
    type: 'LineString',
    coordinates,
  }
}

function routeGeometry(plan: MapCanvasPlan | null | undefined): GeoJsonObject | null {
  if (!plan) {
    return null
  }
  return (
    toLineString(plan.route_geojson) ??
    toLineString(plan.route_geometry)
  )
}

function formatTime(value: string): string {
  const date = new Date(value)
  if (Number.isNaN(date.getTime())) {
    return value
  }
  return date.toLocaleTimeString([], {
    hour: '2-digit',
    minute: '2-digit',
  })
}

function formatMinutes(value: number | null | undefined): string {
  return value == null ? '—' : `${Math.round(value)} mins`
}

function closingMarginMinutes(stop: ScheduledStop): number | null {
  const departure = new Date(stop.departure_iso)
  const date = stop.departure_iso.slice(0, 10)
  const timezone =
    stop.departure_iso.match(/(?:Z|[+-]\d{2}:\d{2})$/)?.[0] ?? ''
  const close = new Date(
    `${date}T${stop.poi.close_time}:00${timezone}`,
  )
  if (
    Number.isNaN(departure.getTime()) ||
    Number.isNaN(close.getTime())
  ) {
    return null
  }
  return Math.round((close.getTime() - departure.getTime()) / 60_000)
}

function maxRainRisk(plan: MapCanvasPlan | null, fallback?: number | null): number | null {
  if (fallback != null) {
    return fallback
  }
  if (plan?.max_rain_prob != null) {
    return plan.max_rain_prob
  }
  const match = plan?.advisory?.match(/(\d+(?:\.\d+)?)%/)
  return match ? Number(match[1]) : null
}

function deadlineBuffer(
  plan: MapCanvasPlan | null,
  fallback?: number | null,
): number | null {
  if (fallback != null) {
    return fallback
  }
  if (plan?.deadline_buffer_minutes != null) {
    return plan.deadline_buffer_minutes
  }
  if (plan?.deadline_margin_mins != null) {
    return plan.deadline_margin_mins
  }
  if (plan?.departure_iso && plan.deadline_iso) {
    const departure = new Date(plan.departure_iso).getTime()
    const deadline = new Date(plan.deadline_iso).getTime()
    if (Number.isFinite(departure) && Number.isFinite(deadline)) {
      return (deadline - departure) / 60_000 - plan.total_duration_minutes
    }
  }
  return null
}

function position(coordinate: Coordinate): LatLngExpression {
  return [coordinate.lat, coordinate.lon]
}

function MapBoundsFitter({
  fitPlan,
}: {
  fitPlan: MapCanvasPlan | null
}) {
  const map = useMap()
  const points = useMemo<LatLngExpression[]>(() => {
    if (!fitPlan) {
      return []
    }
    const positions: LatLngExpression[] = []
    if (fitPlan.origin) {
      positions.push(position(fitPlan.origin))
    }
    for (const stop of fitPlan.stops) {
      positions.push(position(stop.poi))
    }
    return positions
  }, [fitPlan])

  useEffect(() => {
    if (points.length === 0) {
      map.setView(GLOBAL_OVERVIEW, 2)
    } else if (points.length === 1) {
      map.setView(points[0], 14)
    } else {
      map.fitBounds(L.latLngBounds(points), {
        padding: [48, 48],
        maxZoom: 15,
      })
    }
  }, [fitPlan, map, points])

  return null
}

function OriginMarker({ origin }: { origin: Coordinate }) {
  const icon = useMemo(
    () =>
      L.divIcon({
        className: 'leaflet-div-icon custom-div-icon',
        html: '<span class="flex size-full items-center justify-center"><span class="size-3 rounded-full border-2 border-white bg-zinc-950 shadow-[0_0_0_4px_rgba(9,9,11,0.65)]"></span></span>',
        iconSize: [26, 26],
        iconAnchor: [13, 13],
      }),
    [],
  )

  return (
    <Marker position={position(origin)} icon={icon}>
      <Popup>
        <strong>Route origin</strong>
      </Popup>
    </Marker>
  )
}

function InvalidatedMarker({ poi }: { poi: InvalidatedPOI }) {
  const icon = useMemo(
    () =>
      L.divIcon({
        className: 'leaflet-div-icon custom-div-icon',
        html: '<span class="flex size-full items-center justify-center text-2xl font-bold leading-none text-rose-500">X</span>',
        iconSize: [28, 28],
        iconAnchor: [14, 14],
      }),
    [],
  )

  return (
    <Marker position={position(poi)} icon={icon}>
      <Popup>
        <div className="space-y-1">
          <strong>{poi.name}</strong>
          <div>{poi.category}</div>
          {poi.reason && <div>{poi.reason}</div>}
        </div>
      </Popup>
    </Marker>
  )
}

function StopMarker({
  stop,
  index,
}: {
  stop: ScheduledStop
  index: number
}) {
  const icon = useMemo(
    () =>
      L.divIcon({
        className: 'leaflet-div-icon custom-div-icon',
        html: `<span class="flex size-full items-center justify-center rounded-full border-2 border-emerald-100 bg-emerald-500 text-sm font-bold text-emerald-950 shadow-lg">${index + 1}</span>`,
        iconSize: [30, 30],
        iconAnchor: [15, 15],
      }),
    [index],
  )
  const margin = closingMarginMinutes(stop)

  return (
    <Marker position={position(stop.poi)} icon={icon}>
      <Popup>
        <div className="min-w-40 space-y-2">
          <strong className="block text-base">{stop.poi.name}</strong>
          <div>Arrival: {formatTime(stop.arrival_iso)}</div>
          <div>
            Closing margin: {margin == null ? '—' : formatMinutes(margin)}
          </div>
          <div>Exposure: {stop.poi.exposure}</div>
        </div>
      </Popup>
    </Marker>
  )
}

export function MapCanvas({
  activePlan,
  previousPlan = null,
  evaluatedPois,
  invalidatedPois,
  deadlineBufferMinutes,
  maxRainRiskPercent,
  alternativeRoutes = [],
  selectedAlternativeRouteId = null,
  onSelectAlternativeRoute,
}: MapCanvasProps) {
  const fitPlan = activePlan ?? previousPlan
  const origin = activePlan?.origin ?? previousPlan?.origin ?? null
  const status = activePlan?.status ?? 'AWAITING ROUTE'
  const evaluated = evaluatedPois ?? activePlan?.evaluated_pois ?? []
  const invalidated = invalidatedPois ?? activePlan?.invalidated_pois ?? []
  const finalPoiIds = new Set(activePlan?.stops.map((stop) => stop.poi.poi_id))
  const inactiveEvaluated = evaluated.filter(
    (poi) => !finalPoiIds.has(poi.poi_id),
  )
  const oldRoute = routeGeometry(previousPlan)
  const primaryRoute = routeGeometry(activePlan)
  const selectableRoutes = alternativeRoutes.filter(
    (route) => route.route_id !== 'primary',
  )
  const alternativeRoute = selectableRoutes.find(
    (route) => route.route_id === selectedAlternativeRouteId,
  )
  const selectedRoute = alternativeRoute
    ? toLineString(alternativeRoute.polyline)
    : null
  const buffer = deadlineBuffer(activePlan, deadlineBufferMinutes)
  const rainRisk = maxRainRisk(activePlan, maxRainRiskPercent)

  return (
    <section className="flex h-full min-h-[320px] flex-col bg-background text-foreground">
      <header className="z-[1000] flex flex-wrap items-center gap-x-6 gap-y-3 border-b border-border bg-panel px-4 py-3 shadow-lg sm:px-6">
        <div className="flex min-w-48 flex-col gap-1">
          <span className="text-[10px] font-semibold uppercase tracking-[0.18em] text-muted">
            Route status
          </span>
          <span
            className={`w-fit rounded-full border px-3 py-1 text-xs font-semibold tracking-wide ${
              statusStyles[status] ??
              'border-border bg-zinc-800 text-zinc-300'
            }`}
          >
            {status}
          </span>
        </div>
        <Telemetry
          label="Total Duration"
          value={activePlan ? formatMinutes(activePlan.total_duration_minutes) : '—'}
          icon={<Clock3 aria-hidden="true" className="size-4" />}
        />
        <Telemetry
          label="Deadline Buffer"
          value={formatMinutes(buffer)}
          icon={<Timer aria-hidden="true" className="size-4" />}
        />
        <Telemetry
          label="Max Rain Risk"
          value={rainRisk == null ? '—' : `${Math.round(rainRisk)}%`}
          icon={<CloudRain aria-hidden="true" className="size-4" />}
        />
      </header>

      <div className="relative min-h-0 flex-1">
        <MapContainer
          center={GLOBAL_OVERVIEW}
          zoom={2}
          scrollWheelZoom
          className="h-full w-full"
        >
          <TileLayer url={TILE_URL} attribution={TILE_ATTRIBUTION} />
          <MapBoundsFitter fitPlan={fitPlan} />

          {oldRoute && (
            <GeoJSON
              data={oldRoute}
              style={{ color: '#71717A', dashArray: '8, 8', weight: 3 }}
            />
          )}
          {selectedRoute && primaryRoute && (
            <GeoJSON
              data={primaryRoute}
              style={{
                color: '#64748B',
                dashArray: '6, 8',
                opacity: 0.65,
                weight: 3,
              }}
            />
          )}
          {selectableRoutes.map((route, index) => {
            const geometry = toLineString(route.polyline)
            if (!geometry) {
              return null
            }
            const isSelected = route.route_id === selectedAlternativeRouteId
            return (
              <GeoJSON
                key={route.route_id}
                data={geometry}
                style={
                  isSelected
                    ? { color: '#10B981', weight: 4, opacity: 0.95 }
                    : {
                        color: index % 2 === 0 ? '#94A3B8' : '#F59E0B',
                        dashArray: '7, 7',
                        opacity: 0.7,
                        weight: 3,
                      }
                }
                eventHandlers={
                  onSelectAlternativeRoute
                    ? {
                        click: () =>
                          onSelectAlternativeRoute(route.route_id),
                      }
                    : undefined
                }
              />
            )
          })}
          {!selectedRoute && primaryRoute && (
            <GeoJSON
              data={primaryRoute}
              style={{ color: '#10B981', weight: 4 }}
            />
          )}

          {origin && <OriginMarker origin={origin} />}

          {inactiveEvaluated.map((poi) => (
            <CircleMarker
              key={poi.poi_id}
              center={position(poi)}
              radius={4}
              pathOptions={{
                color: '#94A3B8',
                fillColor: '#94A3B8',
                fillOpacity: 0.35,
                opacity: 0.45,
                weight: 1,
              }}
            >
              <Popup>
                <strong>{poi.name}</strong>
              </Popup>
            </CircleMarker>
          ))}

          {invalidated.map((poi) => (
            <InvalidatedMarker key={poi.poi_id} poi={poi} />
          ))}

          {activePlan?.stops.map((stop, index) => (
            <StopMarker
              key={`${stop.errand.item_id}-${stop.poi.poi_id}`}
              stop={stop}
              index={index}
            />
          ))}
        </MapContainer>
      </div>
    </section>
  )
}

function Telemetry({
  label,
  value,
  icon,
}: {
  label: string
  value: string
  icon: ReactNode
}) {
  return (
    <div className="flex min-w-32 items-center gap-2 text-muted">
      <span className="text-emerald-400">{icon}</span>
      <span className="flex flex-col gap-0.5">
        <span className="text-[10px] font-semibold uppercase tracking-[0.14em]">
          {label}
        </span>
        <span className="text-sm font-semibold text-foreground">{value}</span>
      </span>
    </div>
  )
}

import { useState, type ReactNode } from 'react'
import {
  ArrowDownRight,
  ArrowUpRight,
  Clock3,
  CloudRain,
  ExternalLink,
  GitCompareArrows,
  ListChecks,
  Timer,
  TrafficCone,
} from 'lucide-react'

import type {
  AlternativeRoute,
  DiffSummary,
  ScheduledStop,
  TraceStep,
} from '../types'

type TracePhase = TraceStep['phase']
type Tab = 'trace' | 'itinerary'

interface ItineraryStop extends ScheduledStop {
  closing_margin_mins?: number | null
  rain_risk_pct?: number | null
  poi_name?: string
  errand_label?: string
}

interface HealingDiffSummary extends DiffSummary {
  disruption_title?: string
  time_delta_mins?: number | null
  rain_delta_pct?: number | null
  changes?: string[]
  dropped_stops?: string[]
}

export interface ReActTraceProps {
  trace: TraceStep[]
  stops: ItineraryStop[]
  diffSummary?: HealingDiffSummary | null
  rainRiskPercent?: number | null
  hasPlan: boolean
  trafficDelayMins: number | null
  liveEtaMins: number | null
  alternativeRoutes: AlternativeRoute[]
  selectedAlternativeRouteId: string | null
  onSelectAlternativeRoute: (routeId: string | null) => void
  googleMapsUrl: string | null
}

const phaseStyles: Record<TracePhase, string> = {
  THINK: 'border-violet-400/30 bg-violet-400/10 text-violet-200',
  TOOL_CALL: 'border-sky-400/30 bg-sky-400/10 text-sky-200',
  OBSERVE: 'border-amber-400/30 bg-amber-400/10 text-amber-200',
  REFLECT: 'border-cyan-400/30 bg-cyan-400/10 text-cyan-200',
  FINALIZE: 'border-emerald-400/30 bg-emerald-400/10 text-emerald-200',
}

function formatTime(value: string): string {
  const date = new Date(value)
  if (Number.isNaN(date.getTime())) {
    return value
  }
  return date.toLocaleTimeString([], {
    hour: '2-digit',
    minute: '2-digit',
    hourCycle: 'h23',
  })
}

function formatMinutes(value: number | null | undefined): string {
  return value == null ? '—' : `${Math.round(value)} mins`
}

function distinctRoutes(routes: AlternativeRoute[]): AlternativeRoute[] {
  const signatures = new Set<string>()
  return routes.filter((route) => {
    const signature =
      JSON.stringify(route.polyline.coordinates ?? route.polyline) ??
      route.route_id
    if (signatures.has(signature)) {
      return false
    }
    signatures.add(signature)
    return true
  })
}

function formatPercentage(value: number | null | undefined): string {
  return value == null ? '—' : `${Math.round(value)}%`
}

function formatDelta(value: number | null | undefined, unit: string): string {
  if (value == null) {
    return '—'
  }
  const rounded = Math.round(value)
  return `${rounded > 0 ? '+' : ''}${rounded} ${unit}`
}

function formatToolArgs(args: Record<string, unknown> | null): string {
  if (!args || Object.keys(args).length === 0) {
    return ''
  }
  try {
    return JSON.stringify(args)
  } catch {
    return '[Arguments unavailable]'
  }
}

function closingMargin(stop: ItineraryStop): number | null {
  if (stop.closing_margin_mins != null) {
    return stop.closing_margin_mins
  }
  const date = stop.departure_iso.slice(0, 10)
  const timezone =
    stop.departure_iso.match(/(?:Z|[+-]\d{2}:\d{2})$/)?.[0] ?? ''
  const close = new Date(`${date}T${stop.poi.close_time}:00${timezone}`)
  const departure = new Date(stop.departure_iso)
  if (Number.isNaN(close.getTime()) || Number.isNaN(departure.getTime())) {
    return null
  }
  return Math.round((close.getTime() - departure.getTime()) / 60_000)
}

function diffChanges(diff: HealingDiffSummary): string[] {
  if (diff.changes) {
    return diff.changes
  }
  return [
    ...diff.added_stops.map((stop) => `Added ${stop}`),
    ...diff.changed_stops.map((stop) => `Changed ${stop}`),
    ...diff.removed_stops.map((stop) => `Removed ${stop}`),
  ]
}

function TraceCard({ step }: { step: TraceStep }) {
  const args = formatToolArgs(step.tool_args)
  return (
    <article className="rounded-xl border border-border bg-panel p-4">
      <div className="flex flex-wrap items-center gap-2">
        <span className="text-xs font-semibold uppercase tracking-wide text-muted">
          Iteration {step.iteration}
        </span>
        <span
          className={`rounded-full border px-2.5 py-1 text-[10px] font-semibold tracking-wider ${phaseStyles[step.phase]}`}
        >
          {step.phase}
        </span>
        <span className="ml-auto inline-flex items-center gap-1 rounded-full bg-zinc-800 px-2.5 py-1 text-xs text-muted">
          <Timer aria-hidden="true" className="size-3.5" />
          {step.latency_ms == null ? '—' : `${Math.round(step.latency_ms)} ms`}
        </span>
      </div>

      <p className="mt-3 whitespace-pre-wrap text-sm leading-6 text-foreground">
        {step.thought}
      </p>

      {(step.tool_name || args) && (
        <div className="mt-3 rounded-lg border border-border/70 bg-background/70 p-3">
          {step.tool_name && (
            <div className="font-mono text-xs font-semibold text-sky-200">
              {step.tool_name}
            </div>
          )}
          {args && (
            <pre className="mt-1 overflow-x-auto whitespace-pre-wrap break-all font-mono text-xs leading-5 text-muted">
              {args}
            </pre>
          )}
        </div>
      )}

      {step.tool_result_summary && (
        <p className="mt-3 border-l-2 border-border pl-3 text-xs leading-5 text-muted">
          {step.tool_result_summary}
        </p>
      )}
    </article>
  )
}

function DiffCard({ diff }: { diff: HealingDiffSummary }) {
  const changes = diffChanges(diff)
  const droppedStops = diff.dropped_stops ?? diff.removed_stops
  return (
    <article className="rounded-xl border border-emerald-400/30 bg-emerald-400/[0.07] p-4 shadow-[0_0_24px_rgba(16,185,129,0.06)]">
      <div className="flex items-start gap-3">
        <span className="flex size-9 shrink-0 items-center justify-center rounded-lg bg-emerald-400/10 text-emerald-300">
          <GitCompareArrows aria-hidden="true" className="size-5" />
        </span>
        <div className="min-w-0 flex-1">
          <h3 className="font-semibold text-emerald-100">
            Self-Healing Diff Card
          </h3>
          <p className="mt-1 text-sm leading-5 text-muted">
            {diff.disruption_title ?? diff.summary}
          </p>
        </div>
      </div>

      <div className="mt-4 grid grid-cols-2 gap-3">
        <Metric
          label="Time change"
          value={formatDelta(diff.time_delta_mins, 'mins')}
          icon={<Clock3 aria-hidden="true" className="size-4" />}
        />
        <Metric
          label="Rain change"
          value={formatDelta(diff.rain_delta_pct, '%')}
          icon={<CloudRain aria-hidden="true" className="size-4" />}
        />
      </div>

      {changes.length > 0 && (
        <div className="mt-4">
          <h4 className="text-xs font-semibold uppercase tracking-wider text-muted">
            Changes
          </h4>
          <ul className="mt-2 list-disc space-y-1 pl-5 text-sm text-foreground">
            {changes.map((change, index) => (
              <li key={`${change}-${index}`}>{change}</li>
            ))}
          </ul>
        </div>
      )}

      {droppedStops.length > 0 && (
        <div className="mt-4">
          <h4 className="text-xs font-semibold uppercase tracking-wider text-muted">
            Dropped stops
          </h4>
          <ul className="mt-2 list-disc space-y-1 pl-5 text-sm text-amber-200">
            {droppedStops.map((stop, index) => (
              <li key={`${stop}-${index}`}>{stop}</li>
            ))}
          </ul>
        </div>
      )}
    </article>
  )
}

function TrafficRoutesSection({
  hasPlan,
  trafficDelayMins,
  liveEtaMins,
  alternativeRoutes,
  selectedAlternativeRouteId,
  onSelectAlternativeRoute,
  googleMapsUrl,
  totalDwellMins,
}: Pick<
  ReActTraceProps,
  | 'hasPlan'
  | 'trafficDelayMins'
  | 'liveEtaMins'
  | 'alternativeRoutes'
  | 'selectedAlternativeRouteId'
  | 'onSelectAlternativeRoute'
  | 'googleMapsUrl'
> & { totalDwellMins: number }) {
  const routeOptions = distinctRoutes(alternativeRoutes)
  const hasDistinctRoutes = routeOptions.length >= 2
  return (
    <section className="rounded-xl border border-border bg-panel p-4">
      <div className="flex items-center gap-2">
        <TrafficCone aria-hidden="true" className="size-4 text-amber-300" />
        <h3 className="text-sm font-semibold text-foreground">
          Live Traffic &amp; Alternative Routes
        </h3>
      </div>

      {hasDistinctRoutes ? (
        <>
          <div className="mt-3 grid grid-cols-2 gap-3">
            <Metric
              label="Active route ETA"
              value={hasPlan ? formatMinutes(liveEtaMins) : '—'}
              icon={<Clock3 aria-hidden="true" className="size-4" />}
            />
            <Metric
              label="Traffic delay"
              value={
                hasPlan && trafficDelayMins != null
                  ? `+${Math.round(trafficDelayMins)} mins traffic`
                  : '—'
              }
              icon={<TrafficCone aria-hidden="true" className="size-4" />}
            />
          </div>
          <div className="mt-4 space-y-2">
            <h4 className="text-xs font-semibold uppercase tracking-wider text-muted">
              Route options
            </h4>
            {routeOptions.map((route, index) => {
              const isPrimary = route.route_id === 'primary'
              const isSelected = isPrimary
                ? selectedAlternativeRouteId == null
                : route.route_id === selectedAlternativeRouteId
              return (
                <button
                  key={route.route_id}
                  type="button"
                  aria-pressed={isSelected}
                  onClick={() =>
                    onSelectAlternativeRoute(
                      isPrimary || isSelected ? null : route.route_id,
                    )
                  }
                  className={`w-full rounded-lg border p-3 text-left transition focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-violet-400 ${
                    isSelected
                      ? 'border-emerald-400/40 bg-emerald-400/[0.08]'
                      : index % 2 === 0
                        ? 'border-slate-400/20 bg-slate-400/[0.04] hover:border-slate-300/40'
                        : 'border-amber-400/20 bg-amber-400/[0.04] hover:border-amber-300/40'
                  }`}
                >
                  <span className="flex items-center justify-between gap-3">
                    <span className="min-w-0 truncate text-sm font-medium text-foreground">
                      {isPrimary
                        ? 'Route 1 (Fastest)'
                        : `Route ${index + 1} (Alternative)`}
                    </span>
                    {isSelected && (
                      <span className="shrink-0 rounded-full bg-emerald-400/10 px-2 py-0.5 text-[10px] font-semibold text-emerald-200">
                        Active
                      </span>
                    )}
                  </span>
                  <span className="mt-1 block truncate text-xs text-muted">
                    {route.summary}
                  </span>
                  <span className="mt-2 flex flex-wrap gap-x-4 gap-y-1 text-xs text-muted">
                    <span>
                      ETA{' '}
                      {formatMinutes(route.duration_mins + totalDwellMins)}
                    </span>
                    <span>{route.distance_km.toFixed(1)} km</span>
                    <span>
                      +{Math.round(route.traffic_delay_mins)} mins traffic
                    </span>
                  </span>
                </button>
              )
            })}
          </div>
        </>
      ) : (
        <div className="mt-3 flex min-h-10 items-center justify-between gap-3">
          <span className="text-sm text-muted">
            Active route ETA: {hasPlan ? formatMinutes(liveEtaMins) : '—'}
          </span>
          <span className="inline-flex shrink-0 items-center gap-1.5 rounded-full border border-amber-400/25 bg-amber-400/10 px-3 py-1.5 text-xs font-medium text-amber-100">
            <TrafficCone aria-hidden="true" className="size-3.5" />
            {hasPlan && trafficDelayMins != null
              ? `+${Math.round(trafficDelayMins)} mins traffic`
              : 'Traffic delay unavailable'}
          </span>
        </div>
      )}

      <a
        href={googleMapsUrl ?? undefined}
        target="_blank"
        rel="noopener noreferrer"
        aria-disabled={!googleMapsUrl}
        className={`mt-4 flex items-center justify-center gap-2 rounded-lg border px-3 py-2.5 text-sm font-semibold transition focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-violet-400 ${
          googleMapsUrl
            ? 'border-violet-300/30 bg-violet-300/10 text-violet-100 hover:bg-violet-300/15'
            : 'pointer-events-none border-border bg-background text-muted opacity-50'
        }`}
      >
        <ExternalLink aria-hidden="true" className="size-4" />
        Open in Google Maps
      </a>
    </section>
  )
}

function StopCard({
  stop,
  index,
  rainRiskPercent,
}: {
  stop: ItineraryStop
  index: number
  rainRiskPercent?: number | null
}) {
  const margin = closingMargin(stop)
  const rainRisk = stop.rain_risk_pct ?? rainRiskPercent
  return (
    <article className="rounded-xl border border-border bg-panel p-4">
      <div className="flex items-start gap-3">
        <span className="flex size-8 shrink-0 items-center justify-center rounded-full border border-emerald-300/40 bg-emerald-400/10 text-sm font-bold text-emerald-200">
          {index + 1}
        </span>
        <div className="min-w-0 flex-1">
          <h3 className="truncate font-semibold text-foreground">
            {stop.poi_name ?? stop.poi.name}
          </h3>
          <p className="mt-0.5 text-sm text-muted">
            {stop.errand_label ?? stop.errand.name}
          </p>
        </div>
        <span
          className={`shrink-0 rounded-full border px-2.5 py-1 text-[10px] font-semibold uppercase tracking-wide ${
            stop.poi.exposure === 'covered'
              ? 'border-cyan-400/30 bg-cyan-400/10 text-cyan-200'
              : 'border-amber-400/30 bg-amber-400/10 text-amber-200'
          }`}
        >
          {stop.poi.exposure}
        </span>
      </div>

      <div className="mt-4 grid grid-cols-2 gap-3 text-sm">
        <div>
          <span className="block text-xs text-muted">Schedule</span>
          <span className="mt-1 block font-medium text-foreground">
            {formatTime(stop.arrival_iso)} → {formatTime(stop.departure_iso)}
          </span>
        </div>
        <div>
          <span className="block text-xs text-muted">Closing margin</span>
          <span
            className={`mt-1 block font-medium ${
              margin != null && margin < 0
                ? 'text-rose-300'
                : 'text-emerald-200'
            }`}
          >
            {formatMinutes(margin)}
          </span>
        </div>
        <div>
          <span className="block text-xs text-muted">Leg duration</span>
          <span className="mt-1 block font-medium text-foreground">
            {formatMinutes(stop.travel_time_minutes)}
          </span>
        </div>
        <div>
          <span className="block text-xs text-muted">Rain risk</span>
          <span className="mt-1 inline-flex items-center gap-1 font-medium text-foreground">
            <CloudRain aria-hidden="true" className="size-3.5 text-sky-300" />
            {formatPercentage(rainRisk)}
          </span>
        </div>
      </div>
    </article>
  )
}

function Metric({
  label,
  value,
  icon,
}: {
  label: string
  value: string
  icon: ReactNode
}) {
  const isPositive = value.startsWith('+')
  const isNegative = value.startsWith('-')
  return (
    <div className="rounded-lg border border-border/70 bg-background/50 p-3">
      <span className="flex items-center gap-1.5 text-xs text-muted">
        {icon}
        {label}
      </span>
      <span
        className={`mt-1 flex items-center gap-1 text-sm font-semibold ${
          isPositive
            ? 'text-rose-200'
            : isNegative
              ? 'text-emerald-200'
              : 'text-foreground'
        }`}
      >
        {isPositive && <ArrowUpRight aria-hidden="true" className="size-4" />}
        {isNegative && <ArrowDownRight aria-hidden="true" className="size-4" />}
        {value}
      </span>
    </div>
  )
}

export function ReActTrace({
  trace,
  stops,
  diffSummary,
  rainRiskPercent,
  hasPlan,
  trafficDelayMins,
  liveEtaMins,
  alternativeRoutes,
  selectedAlternativeRouteId,
  onSelectAlternativeRoute,
  googleMapsUrl,
}: ReActTraceProps) {
  const [activeTab, setActiveTab] = useState<Tab>('trace')
  const totalDwellMins = stops.reduce((total, stop) => {
    const arrival = new Date(stop.arrival_iso).getTime()
    const departure = new Date(stop.departure_iso).getTime()
    if (!Number.isFinite(arrival) || !Number.isFinite(departure)) {
      return total
    }
    return total + Math.max(0, (departure - arrival) / 60_000)
  }, 0)

  return (
    <section className="flex h-full min-h-0 flex-col bg-background text-foreground">
      <div
        aria-label="Route details"
        className="flex border-b border-border bg-panel px-4"
        role="tablist"
      >
        <button
          type="button"
          id="react-trace-tab"
          aria-controls="react-trace-panel"
          aria-selected={activeTab === 'trace'}
          role="tab"
          onClick={() => setActiveTab('trace')}
          className={`flex items-center gap-2 border-b-2 px-3 py-3 text-sm font-medium transition ${
            activeTab === 'trace'
              ? 'border-violet-300 text-foreground'
              : 'border-transparent text-muted hover:text-foreground'
          }`}
        >
          <ListChecks aria-hidden="true" className="size-4" />
          Autonomous ReAct Trace
          <span className="rounded-full bg-zinc-800 px-2 py-0.5 text-xs text-muted">
            {trace.length}
          </span>
        </button>
        <button
          type="button"
          id="verified-itinerary-tab"
          aria-controls="verified-itinerary-panel"
          aria-selected={activeTab === 'itinerary'}
          role="tab"
          onClick={() => setActiveTab('itinerary')}
          className={`border-b-2 px-3 py-3 text-sm font-medium transition ${
            activeTab === 'itinerary'
              ? 'border-emerald-300 text-foreground'
              : 'border-transparent text-muted hover:text-foreground'
          }`}
        >
          Verified Itinerary
        </button>
      </div>

      {activeTab === 'trace' ? (
        <div
          id="react-trace-panel"
          role="tabpanel"
          aria-labelledby="react-trace-tab"
          className="min-h-0 flex-1 space-y-3 overflow-y-auto p-4"
        >
          {trace.length > 0 ? (
            trace.map((step, index) => (
              <TraceCard key={`${step.iteration}-${step.phase}-${index}`} step={step} />
            ))
          ) : (
            <p className="rounded-xl border border-border bg-panel p-4 text-sm text-muted">
              No autonomous trace steps are available.
            </p>
          )}
        </div>
      ) : (
        <div
          id="verified-itinerary-panel"
          role="tabpanel"
          aria-labelledby="verified-itinerary-tab"
          className="min-h-0 flex-1 space-y-3 overflow-y-auto p-4"
        >
          <TrafficRoutesSection
            hasPlan={hasPlan}
            trafficDelayMins={trafficDelayMins}
            liveEtaMins={liveEtaMins}
            alternativeRoutes={alternativeRoutes}
            selectedAlternativeRouteId={selectedAlternativeRouteId}
            onSelectAlternativeRoute={onSelectAlternativeRoute}
            googleMapsUrl={googleMapsUrl}
            totalDwellMins={totalDwellMins}
          />
          {diffSummary && <DiffCard diff={diffSummary} />}
          {stops.map((stop, index) => (
            <StopCard
              key={`${stop.errand.item_id}-${stop.poi.poi_id}`}
              stop={stop}
              index={index}
              rainRiskPercent={rainRiskPercent}
            />
          ))}
          {stops.length === 0 && (
            <p className="rounded-xl border border-border bg-panel p-4 text-sm text-muted">
              No verified itinerary stops are available.
            </p>
          )}
        </div>
      )}
    </section>
  )
}

import { useState, type ReactNode } from 'react'
import {
  ArrowDownRight,
  ArrowUpRight,
  Clock3,
  CloudRain,
  GitCompareArrows,
  ListChecks,
  Timer,
} from 'lucide-react'

import type { DiffSummary, ScheduledStop, TraceStep } from '../types'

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
}: ReActTraceProps) {
  const [activeTab, setActiveTab] = useState<Tab>('trace')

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

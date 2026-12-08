import { useState } from 'react'
import {
  Activity,
  AlertCircle,
  CheckCircle2,
  LoaderCircle,
  Route,
  X,
} from 'lucide-react'

import { createPlan, injectDisruption } from './api'
import {
  ChaosPanel,
  type ChaosPanelForm,
  type DisruptionType,
} from './components/ChaosPanel'
import { MapCanvas } from './components/MapCanvas'
import { ReActTrace } from './components/ReActTrace'
import type {
  DiffSummary,
  ItineraryPlan,
  PlanRequest,
  TraceStep,
} from './types'

function messageFromError(error: unknown): string {
  return error instanceof Error ? error.message : 'An unexpected error occurred.'
}

function localDateTime(time: string, date = new Date()): Date {
  const [hours, minutes] = time.split(':').map(Number)
  const value = new Date(date)
  value.setHours(hours, minutes, 0, 0)
  return value
}

function createPlanRequest(form: ChaosPanelForm): PlanRequest {
  const now = new Date()
  const departure = localDateTime(form.departureTime, now)
  const deadline = localDateTime(form.deadlineTime, now)
  if (deadline <= departure) {
    deadline.setDate(deadline.getDate() + 1)
  }
  return {
    prompt: form.prompt.trim(),
    start_time: departure.toISOString(),
    end_time: deadline.toISOString(),
    travel_mode: form.travelMode,
  }
}

function rainRisk(plan: ItineraryPlan | null): number | null {
  const match = plan?.advisory?.match(/(\d+(?:\.\d+)?)%/)
  return match ? Number(match[1]) : null
}

function disruptionLabel(type: DisruptionType): string {
  switch (type) {
    case 'rain_surge':
      return 'RAIN RECOVERY'
    case 'store_closed':
      return 'STORE RECOVERY'
    case 'traffic_delay':
      return 'TRAFFIC RECOVERY'
  }
}

function App() {
  const [sessionId, setSessionId] = useState<string | null>(null)
  const [activePlan, setActivePlan] = useState<ItineraryPlan | null>(null)
  const [previousPlan, setPreviousPlan] = useState<ItineraryPlan | null>(null)
  const [trace, setTrace] = useState<TraceStep[]>([])
  const [diffSummary, setDiffSummary] = useState<DiffSummary | null>(null)
  const [rationale, setRationale] = useState('')
  const [isLoading, setIsLoading] = useState(false)
  const [activeDisruption, setActiveDisruption] =
    useState<DisruptionType | null>(null)
  const [error, setError] = useState<string | null>(null)

  async function handleGenerateRoute(form: ChaosPanelForm): Promise<void> {
    setIsLoading(true)
    setActiveDisruption(null)
    setError(null)
    setPreviousPlan(null)
    setDiffSummary(null)
    try {
      const response = await createPlan(createPlanRequest(form))
      setSessionId(response.session_id)
      setActivePlan(response.plan)
      setTrace(response.trace)
      setRationale(response.agent_rationale)
    } catch (requestError) {
      setError(messageFromError(requestError))
      throw requestError
    } finally {
      setIsLoading(false)
    }
  }

  async function handleInjectDisruption(
    type: DisruptionType,
  ): Promise<void> {
    if (!activePlan || !sessionId) {
      const requestError = new Error(
        'Generate a route before injecting a disruption.',
      )
      setError(requestError.message)
      throw requestError
    }

    setIsLoading(true)
    setActiveDisruption(type)
    setError(null)
    try {
      const response = await injectDisruption({
        plan: activePlan,
        disruption_type: type,
        session_id: sessionId,
      })
      setPreviousPlan(response.previous_plan)
      setActivePlan(response.updated_plan)
      setTrace(response.recovery_trace)
      setDiffSummary(response.diff_summary)
      setRationale(response.agent_rationale)
    } catch (requestError) {
      setError(messageFromError(requestError))
      throw requestError
    } finally {
      setIsLoading(false)
      setActiveDisruption(null)
    }
  }

  const statusText = isLoading
    ? activeDisruption
      ? disruptionLabel(activeDisruption)
      : 'PLANNING ROUTE'
    : activePlan
      ? 'SYSTEM LIVE'
      : 'AWAITING ROUTE'

  return (
    <div className="flex h-screen min-h-0 flex-col overflow-hidden bg-[#09090B] text-zinc-100">
      <header className="z-20 flex min-h-16 shrink-0 items-center justify-between border-b border-[#27272A] bg-[#111113] px-4 sm:px-6">
        <div className="flex items-center gap-3">
          <span className="flex size-9 items-center justify-center rounded-xl border border-emerald-400/20 bg-emerald-400/10 text-emerald-300">
            <Route aria-hidden="true" className="size-5" />
          </span>
          <div>
            <h1 className="text-sm font-bold tracking-[0.12em] text-zinc-100">
              ROUTEGUARD
            </h1>
            <p className="text-[10px] uppercase tracking-[0.16em] text-zinc-500">
              Autonomous route command center
            </p>
          </div>
        </div>

        <div
          aria-live="polite"
          className="flex items-center gap-2 rounded-full border border-[#27272A] bg-[#09090B] px-3 py-1.5"
        >
          {isLoading ? (
            <LoaderCircle
              aria-hidden="true"
              className="size-3.5 animate-spin text-amber-300"
            />
          ) : activePlan ? (
            <CheckCircle2
              aria-hidden="true"
              className="size-3.5 text-emerald-400"
            />
          ) : (
            <Activity aria-hidden="true" className="size-3.5 text-zinc-500" />
          )}
          <span className="text-[10px] font-semibold tracking-[0.12em] text-zinc-300">
            {statusText}
          </span>
          {!isLoading && activePlan && (
            <span className="relative ml-0.5 flex size-2">
              <span className="absolute inline-flex size-full animate-ping rounded-full bg-emerald-400 opacity-50" />
              <span className="relative inline-flex size-2 rounded-full bg-emerald-400" />
            </span>
          )}
        </div>
      </header>

      <main className="grid min-h-0 flex-1 grid-cols-1 overflow-y-auto lg:grid-cols-[minmax(300px,340px)_minmax(0,1fr)_minmax(340px,390px)] lg:overflow-hidden">
        <div className="min-h-[560px] overflow-y-auto border-b border-[#27272A] bg-[#09090B] lg:min-h-0 lg:border-b-0 lg:border-r">
          <ChaosPanel
            hasActivePlan={activePlan !== null && sessionId !== null}
            onGenerateRoute={handleGenerateRoute}
            onInjectDisruption={handleInjectDisruption}
          />
        </div>

        <div className="h-[65vh] min-h-[480px] border-b border-[#27272A] lg:h-auto lg:min-h-0 lg:border-b-0 lg:border-r">
          <MapCanvas
            activePlan={activePlan}
            previousPlan={previousPlan}
            maxRainRiskPercent={rainRisk(activePlan)}
          />
        </div>

        <div className="h-[70vh] min-h-[520px] overflow-hidden bg-[#09090B] lg:h-auto lg:min-h-0">
          <ReActTrace
            trace={trace}
            stops={activePlan?.stops ?? []}
            diffSummary={diffSummary}
            rainRiskPercent={rainRisk(activePlan)}
          />
        </div>
      </main>

      <footer className="z-20 flex shrink-0 flex-col gap-3 border-t border-[#27272A] bg-[#111113] px-4 py-3 sm:flex-row sm:items-center sm:px-6">
        <div className="flex min-w-0 flex-1 items-start gap-3">
          <span className="mt-0.5 text-emerald-300">
            <Activity aria-hidden="true" className="size-4" />
          </span>
          <div className="min-w-0">
            <h2 className="text-[10px] font-semibold uppercase tracking-[0.16em] text-zinc-500">
              Executive rationale
            </h2>
            <p
              aria-live="polite"
              className="mt-1 line-clamp-2 text-xs leading-5 text-zinc-300"
            >
              {rationale ||
                'Generate a route to see the planner’s rationale and recovery decisions.'}
            </p>
          </div>
        </div>

        {error && (
          <div
            role="alert"
            className="flex max-w-2xl items-start gap-2 rounded-lg border border-rose-500/30 bg-rose-500/10 px-3 py-2 text-xs text-rose-200"
          >
            <AlertCircle
              aria-hidden="true"
              className="mt-0.5 size-4 shrink-0"
            />
            <p className="min-w-0 flex-1">{error}</p>
            <button
              type="button"
              aria-label="Dismiss error"
              onClick={() => setError(null)}
              className="rounded p-0.5 text-rose-200/80 transition hover:bg-rose-400/10 hover:text-rose-100 focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-rose-300"
            >
              <X aria-hidden="true" className="size-4" />
            </button>
          </div>
        )}
      </footer>
    </div>
  )
}

export default App

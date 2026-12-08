import { useState, type FormEvent } from 'react'
import {
  CarFront,
  CloudRain,
  Clock,
  LoaderCircle,
  MapPin,
  Route,
  Sparkles,
  Store,
  TrafficCone,
} from 'lucide-react'

export type TravelMode = 'bike' | 'car'
export type DisruptionType = 'rain_surge' | 'store_closed' | 'traffic_delay'

export interface ChaosPanelForm {
  prompt: string
  departureTime: string
  deadlineTime: string
  travelMode: TravelMode
}

export interface ChaosPanelProps {
  hasActivePlan: boolean
  onGenerateRoute: (form: ChaosPanelForm) => Promise<void> | void
  onInjectDisruption: (type: DisruptionType) => Promise<void> | void
}

interface DemoPreset extends ChaosPanelForm {
  name: string
}

const demoPresets: DemoPreset[] = [
  {
    name: 'Sholinganallur Evening Errands (Rain Risk)',
    prompt:
      'Start at Sholinganallur OMR, Chennai. Pick up prescription medicines at a pharmacy, buy groceries at a supermarket, and drop a parcel at a courier office before returning home.',
    departureTime: '17:30',
    deadlineTime: '19:00',
    travelMode: 'bike',
  },
  {
    name: 'T. Nagar Rush Hour Multi-Stop',
    prompt:
      'Start at Pondy Bazaar, T. Nagar, Chennai. Visit a bank, pick up pastries from a bakery, and stop by a pharmacy.',
    departureTime: '16:45',
    deadlineTime: '18:15',
    travelMode: 'car',
  },
  {
    name: 'Indiranagar Urgent Pickup',
    prompt:
      'Start at 100 Feet Road, Indiranagar, Bengaluru. Drop registered mail at a post office, buy tools at a hardware store, and grab coffee at a cafe.',
    departureTime: '17:15',
    deadlineTime: '18:30',
    travelMode: 'bike',
  },
]

const disruptionCards = [
  {
    type: 'rain_surge',
    title: 'Sudden Cloudburst (90% Rain)',
    description: 'Simulate a sudden rain surge after departure.',
    Icon: CloudRain,
  },
  {
    type: 'store_closed',
    title: 'Unexpected Store Closure',
    description: 'Close the next upcoming stop and find an alternative.',
    Icon: Store,
  },
  {
    type: 'traffic_delay',
    title: 'Severe Traffic Bottleneck (+25m)',
    description: 'Apply severe traffic and a 25-minute bottleneck.',
    Icon: TrafficCone,
  },
] as const

function getErrorMessage(error: unknown): string {
  return error instanceof Error ? error.message : 'Something went wrong.'
}

export function ChaosPanel({
  hasActivePlan,
  onGenerateRoute,
  onInjectDisruption,
}: ChaosPanelProps) {
  const [form, setForm] = useState<ChaosPanelForm>({
    prompt: '',
    departureTime: '',
    deadlineTime: '',
    travelMode: 'bike',
  })
  const [isGenerating, setIsGenerating] = useState(false)
  const [activeDisruption, setActiveDisruption] =
    useState<DisruptionType | null>(null)
  const [errorMessage, setErrorMessage] = useState<string | null>(null)

  function applyPreset(preset: DemoPreset) {
    setForm({
      prompt: preset.prompt,
      departureTime: preset.departureTime,
      deadlineTime: preset.deadlineTime,
      travelMode: preset.travelMode,
    })
    setErrorMessage(null)
  }

  function updateForm<Key extends keyof ChaosPanelForm>(
    key: Key,
    value: ChaosPanelForm[Key],
  ) {
    setForm((current) => ({ ...current, [key]: value }))
    setErrorMessage(null)
  }

  async function handleGenerate(event: FormEvent<HTMLFormElement>) {
    event.preventDefault()
    setErrorMessage(null)
    setIsGenerating(true)
    try {
      await onGenerateRoute({ ...form, prompt: form.prompt.trim() })
    } catch (error) {
      setErrorMessage(getErrorMessage(error))
    } finally {
      setIsGenerating(false)
    }
  }

  async function handleDisruption(type: DisruptionType) {
    setErrorMessage(null)
    setActiveDisruption(type)
    try {
      await onInjectDisruption(type)
    } catch (error) {
      setErrorMessage(getErrorMessage(error))
    } finally {
      setActiveDisruption(null)
    }
  }

  return (
    <aside className="flex w-full flex-col gap-6 bg-background p-5 text-foreground">
      <header className="space-y-2">
        <div className="flex items-center gap-2 text-sm font-medium uppercase tracking-[0.18em] text-muted">
          <MapPin aria-hidden="true" className="size-4 text-violet-300" />
          RouteGuard
        </div>
        <h1 className="text-2xl font-semibold tracking-tight text-foreground">
          Plan your route
        </h1>
        <p className="text-sm leading-6 text-muted">
          Describe your errands and let the autonomous planner handle the route.
        </p>
      </header>

      <section aria-labelledby="demo-presets-title" className="space-y-3">
        <h2
          id="demo-presets-title"
          className="text-xs font-semibold uppercase tracking-wider text-muted"
        >
          Demo presets
        </h2>
        <div className="flex flex-wrap gap-2">
          {demoPresets.map((preset) => (
            <button
              key={preset.name}
              type="button"
              onClick={() => applyPreset(preset)}
              className="rounded-full border border-border bg-panel px-3 py-2 text-left text-xs font-medium text-muted transition hover:border-violet-400/50 hover:text-foreground focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-violet-400"
            >
              {preset.name}
            </button>
          ))}
        </div>
      </section>

      <form className="flex flex-col gap-5" onSubmit={handleGenerate}>
        <label className="flex flex-col gap-2 text-sm font-medium text-foreground">
          Errands and starting location
          <textarea
            required
            rows={5}
            value={form.prompt}
            onChange={(event) => updateForm('prompt', event.target.value)}
            placeholder="Describe where to start, what to do, and when you need to return."
            className="min-h-32 resize-y rounded-xl border border-border bg-panel px-4 py-3 text-sm leading-6 text-foreground outline-none placeholder:text-muted/70 focus:border-violet-400/70 focus:ring-2 focus:ring-violet-400/20"
          />
        </label>

        <div className="grid grid-cols-2 gap-3">
          <label className="flex flex-col gap-2 text-sm font-medium text-foreground">
            Departure Time
            <span className="relative">
              <ClockIcon />
              <input
                required
                type="time"
                value={form.departureTime}
                onChange={(event) =>
                  updateForm('departureTime', event.target.value)
                }
                className="w-full rounded-xl border border-border bg-panel py-3 pl-10 pr-3 text-sm text-foreground outline-none focus:border-violet-400/70 focus:ring-2 focus:ring-violet-400/20"
              />
            </span>
          </label>
          <label className="flex flex-col gap-2 text-sm font-medium text-foreground">
            Hard Deadline
            <span className="relative">
              <ClockIcon />
              <input
                required
                type="time"
                value={form.deadlineTime}
                onChange={(event) =>
                  updateForm('deadlineTime', event.target.value)
                }
                className="w-full rounded-xl border border-border bg-panel py-3 pl-10 pr-3 text-sm text-foreground outline-none focus:border-violet-400/70 focus:ring-2 focus:ring-violet-400/20"
              />
            </span>
          </label>
        </div>

        <fieldset className="space-y-2">
          <legend className="text-sm font-medium text-foreground">
            Travel Mode
          </legend>
          <div className="grid grid-cols-2 rounded-xl border border-border bg-panel p-1">
            <button
              type="button"
              aria-pressed={form.travelMode === 'bike'}
              onClick={() => updateForm('travelMode', 'bike')}
              className={`flex items-center justify-center gap-2 rounded-lg px-3 py-2.5 text-sm font-medium transition focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-violet-400 ${
                form.travelMode === 'bike'
                  ? 'bg-violet-400/15 text-violet-200'
                  : 'text-muted hover:text-foreground'
              }`}
            >
              <Route aria-hidden="true" className="size-4" />
              Two-Wheeler / Bike
            </button>
            <button
              type="button"
              aria-pressed={form.travelMode === 'car'}
              onClick={() => updateForm('travelMode', 'car')}
              className={`flex items-center justify-center gap-2 rounded-lg px-3 py-2.5 text-sm font-medium transition focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-violet-400 ${
                form.travelMode === 'car'
                  ? 'bg-violet-400/15 text-violet-200'
                  : 'text-muted hover:text-foreground'
              }`}
            >
              <CarFront aria-hidden="true" className="size-4" />
              Car
            </button>
          </div>
        </fieldset>

        <button
          type="submit"
          disabled={
            isGenerating ||
            !form.prompt.trim() ||
            !form.departureTime ||
            !form.deadlineTime
          }
          className="flex items-center justify-center gap-2 rounded-xl bg-violet-400 px-4 py-3 text-sm font-semibold text-zinc-950 transition hover:bg-violet-300 focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-violet-300 disabled:cursor-not-allowed disabled:opacity-50"
        >
          {isGenerating ? (
            <LoaderCircle aria-hidden="true" className="size-4 animate-spin" />
          ) : (
            <Sparkles aria-hidden="true" className="size-4" />
          )}
          {isGenerating ? 'Generating Route...' : 'Generate Autonomous Route'}
        </button>
      </form>

      {errorMessage && (
        <p
          role="alert"
          className="rounded-lg border border-red-500/30 bg-red-500/10 px-3 py-2 text-sm text-red-200"
        >
          {errorMessage}
        </p>
      )}

      <fieldset
        disabled={!hasActivePlan || isGenerating || activeDisruption !== null}
        className={`space-y-3 border-t border-border pt-5 ${
          !hasActivePlan ? 'opacity-50' : ''
        }`}
      >
        <legend className="px-1 text-sm font-semibold text-foreground">
          Live Chaos Injection
        </legend>
        <p className="text-xs leading-5 text-muted">
          {hasActivePlan
            ? 'Test how your active route responds to a disruption.'
            : 'Generate a route to enable live disruptions.'}
        </p>
        <div className="flex flex-col gap-2">
          {disruptionCards.map(({ type, title, description, Icon }) => (
            <button
              key={type}
              type="button"
              onClick={() => void handleDisruption(type)}
              className="flex items-center gap-3 rounded-xl border border-border bg-panel p-3 text-left transition hover:border-violet-400/50 hover:bg-zinc-900 focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-violet-400 disabled:cursor-not-allowed disabled:hover:border-border"
            >
              {activeDisruption === type ? (
                <LoaderCircle
                  aria-hidden="true"
                  className="size-5 shrink-0 animate-spin text-violet-300"
                />
              ) : (
                <Icon
                  aria-hidden="true"
                  className="size-5 shrink-0 text-violet-300"
                />
              )}
              <span className="min-w-0 flex-1">
                <span className="block text-sm font-medium text-foreground">
                  {title}
                </span>
                <span className="mt-1 block text-xs leading-5 text-muted">
                  {description}
                </span>
              </span>
            </button>
          ))}
        </div>
      </fieldset>
    </aside>
  )
}

function ClockIcon() {
  return (
    <span className="pointer-events-none absolute inset-y-0 left-3 flex items-center text-muted">
      <Clock aria-hidden="true" className="size-4" />
    </span>
  )
}

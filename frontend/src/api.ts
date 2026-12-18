import type {
  DisruptRequest,
  DisruptResponse,
  PlanRequest,
  PlanResponse,
} from './types'

const API_BASE_URL = import.meta.env.VITE_API_URL || ''

function isRecord(value: unknown): value is Record<string, unknown> {
  return typeof value === 'object' && value !== null
}

function formatDetail(detail: unknown): string | undefined {
  if (typeof detail === 'string' && detail.length > 0) {
    return detail
  }

  if (Array.isArray(detail)) {
    const messages = detail
      .map((entry) => {
        if (!isRecord(entry)) {
          return JSON.stringify(entry)
        }

        const message = typeof entry.msg === 'string' ? entry.msg : undefined
        const location = Array.isArray(entry.loc)
          ? entry.loc.map(String).join('.')
          : undefined
        return message && location ? `${location}: ${message}` : message
      })
      .filter((message): message is string => Boolean(message))

    return messages.length > 0 ? messages.join('; ') : undefined
  }

  if (isRecord(detail)) {
    return JSON.stringify(detail)
  }
}

async function postJson<T>(path: string, body: unknown): Promise<T> {
  const response = await fetch(`${API_BASE_URL}${path}`, {
    method: 'POST',
    headers: {
      'Content-Type': 'application/json',
    },
    body: JSON.stringify(body),
  })

  if (!response.ok) {
    let detail: unknown
    try {
      const payload: unknown = await response.json()
      if (isRecord(payload)) {
        detail = payload.detail
      }
    } catch {
      detail = undefined
    }

    const message =
      formatDetail(detail) || response.statusText || 'Unknown API error'
    throw new Error(`API request failed (${response.status}): ${message}`)
  }

  return (await response.json()) as T
}

export function createPlan(req: PlanRequest): Promise<PlanResponse> {
  return postJson<PlanResponse>('/api/plan', req)
}

export function injectDisruption(
  req: DisruptRequest,
): Promise<DisruptResponse> {
  return postJson<DisruptResponse>('/api/disrupt', req)
}
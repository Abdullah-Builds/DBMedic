export type Query = Record<string, string | number | undefined>

async function get<T>(path: string, params: Query = {}): Promise<T> {
  const url = new URL(path, window.location.origin)
  Object.entries(params).forEach(([key, value]) => {
    if (value != null) url.searchParams.set(key, String(value))
  })
  const res = await fetch(url)
  if (!res.ok) throw new Error(`${res.status} ${res.statusText}`)
  return res.json() as Promise<T>
}

export type Health = { status: 'healthy' }
export type Event = Record<string, unknown>
export type EventResponse = { events?: Event[]; incidents?: Event[]; data?: Event[] }

export const api = {
  health: () => get<Health>('/health'),
  root: () => get<{ project: string; status: string }>('/'),
  logs: (params?: Query) => get<EventResponse>('/api/v1/postgresql/logs', params),
  events: (params?: Query) => get<EventResponse>('/api/v1/monitoring/events', params),
  incidents: (params?: Query) => get<EventResponse>('/api/v1/incidents', params),
}

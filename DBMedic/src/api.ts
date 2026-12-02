import type { PublicIncident } from './investigationApi'

type ListQuery = {
  limit?: number
  since?: string
}
type EvidenceQuery = ListQuery & { database?: string; until?: string }
type EventsQuery = EvidenceQuery & { dataset?: string }

export type LogEntry = {
  normalized_incident?: PublicIncident | null
  database?: string | null
  timestamp: string | null
  severity: string | null
  error_message: string | null
  event: { id?: string }
}

export type MonitoringEvent = {
  id?: string
  '@timestamp'?: string
  data_stream?: { dataset?: string }
  event?: { dataset?: string }
  log?: { level?: string }
  message?: string
  postgresql?: Record<string, unknown>
}

export type Incident = {
  normalized_incident?: PublicIncident | null
  incident_id: string
  source: 'fault_injection' | 'elasticsearch'
  scenario?: string
  database: string | null
  finished_at?: string
  started_at?: string
  timestamp?: string
  severity?: string | null
  error_message?: string | null
}

async function get<T>(
  path: string,
  signal: AbortSignal,
  params: EventsQuery = {},
): Promise<T> {
  const url = new URL(path, window.location.origin)
  Object.entries(params).forEach(([key, value]) => {
    if (value != null) url.searchParams.set(key, String(value))
  })
  const res = await fetch(url, { signal: AbortSignal.any([signal, AbortSignal.timeout(10000)]) })
  if (!res.ok) throw new Error(`Request returned HTTP ${res.status}`)
  return res.json() as Promise<T>
}

export const api = {
  health: (signal: AbortSignal) => get<{ status: 'healthy' }>('/health', signal),
  logs: (params: EvidenceQuery, signal: AbortSignal) =>
    get<{ count: number; events: LogEntry[] }>('/api/v1/postgresql/logs', signal, params),
  events: (params: EventsQuery, signal: AbortSignal) =>
    get<{ count: number; events: MonitoringEvent[] }>('/api/v1/monitoring/events', signal, params),
  incidents: (params: ListQuery, signal: AbortSignal) =>
    get<{ count: number; incidents: Incident[] }>('/api/v1/incidents', signal, params),
}

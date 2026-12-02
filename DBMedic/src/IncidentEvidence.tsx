import { useCallback, useMemo } from 'react'
import { PanelFeedback } from './PanelFeedback'
import { api, type Incident, type MonitoringEvent } from './api'
import { logEventWindow } from './logEventWindow'
import { monitoringMessage } from './monitoringMessage'
import { useResource } from './useResource'

const EVIDENCE_LIMIT = 100
// Faults can finish in under a second. Match the margin the investigation API uses.
const INCIDENT_PADDING_MS = 30_000

function EvidenceSource<T>({ title, load, describe }: {
  title: string
  load: (signal: AbortSignal) => Promise<{ events: T[] }>
  describe: (event: T) => string
}) {
  const result = useResource(load, 0, 0)
  const count = result.status === 'ready' ? result.data.events.length : undefined
  return <details className="panel evidence-source">
    <summary><h3>{title}</h3>{count !== undefined && <span>{count === 1 ? '1 record' : `${count} records`}</span>}
      {result.status === 'failed' && <span>Unavailable</span>}</summary>
    {result.status === 'loading' && <p>Loading {title}…</p>}
    <PanelFeedback status={result.status} unavailable={`${title} unavailable.`}
      empty={result.status === 'ready' && result.data.events.length === 0}>
      No {title.toLowerCase()} in this window.
    </PanelFeedback>
    {result.status === 'ready' && <>
      {result.data.events.length >= EVIDENCE_LIMIT && <p>Result limit reached ({EVIDENCE_LIMIT}).</p>}
      {result.data.events.length > 0 && (
        <ul>{result.data.events.map((event, index) => (
          <li key={index}>{describe(event) || 'No event details available'}</li>
        ))}</ul>
      )}
    </>}
  </details>
}

function describeMetric(event: MonitoringEvent) {
  return [event['@timestamp'], monitoringMessage(event)]
    .filter(Boolean).join(' · ')
}

function EvidenceWindow({ database, since, until }: { database: string; since: string; until: string }) {
  const scope = useMemo(() => ({ database, since, until, limit: EVIDENCE_LIMIT }), [database, since, until])
  const logs = useCallback((signal: AbortSignal) => api.logs(scope, signal), [scope])
  const activity = useCallback((signal: AbortSignal) =>
    api.events({ ...scope, dataset: 'postgresql.activity' }, signal), [scope])
  const databaseMetrics = useCallback((signal: AbortSignal) =>
    api.events({ ...scope, dataset: 'postgresql.database' }, signal), [scope])

  return <>
    <p>{database} · {since} to {until} (UTC)</p>
    <EvidenceSource title="PostgreSQL logs" load={logs}
      describe={e => [e.timestamp, e.severity, e.error_message].filter(Boolean).join(' · ')} />
    <EvidenceSource title="PostgreSQL activity" load={activity} describe={describeMetric} />
    <EvidenceSource title="PostgreSQL database metrics" load={databaseMetrics} describe={describeMetric} />
  </>
}

export function IncidentEvidence({ incident }: { incident: Incident }) {
  const isElasticsearchEvent = incident.source === 'elasticsearch'
  const eventTime = Date.parse(incident.timestamp ?? '')
  const window = isElasticsearchEvent
    ? logEventWindow(incident.timestamp)
    : incidentWindow(incident.started_at, incident.finished_at)
  const eventTimestamp = isElasticsearchEvent && Number.isFinite(eventTime)
    ? new Date(eventTime).toISOString()
    : undefined
  return <section className="incident-evidence" aria-label="Selected incident evidence">
    <h2>Evidence for {isElasticsearchEvent ? 'log event' : 'incident'} {incident.incident_id}</h2>
    {eventTimestamp && <p>Elasticsearch · <time dateTime={eventTimestamp}>{eventTimestamp}</time></p>}
    {incident.database && window
      ? <EvidenceWindow database={incident.database} since={window.start} until={window.end} />
      : <p>Evidence unavailable because the database or incident window is missing or invalid.</p>}
  </section>
}

function incidentWindow(startedAt?: string | null, finishedAt?: string | null) {
  const start = Date.parse(startedAt ?? '')
  const end = Date.parse(finishedAt ?? '')
  if (!Number.isFinite(start) || !Number.isFinite(end) || end < start) return undefined
  return {
    start: new Date(start - INCIDENT_PADDING_MS).toISOString(),
    end: new Date(end + INCIDENT_PADDING_MS).toISOString(),
  }
}

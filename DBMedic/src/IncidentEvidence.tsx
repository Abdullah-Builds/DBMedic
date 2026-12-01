import { useCallback, useMemo } from 'react'
import { PanelFeedback } from './PanelFeedback'
import { api, type Incident, type MonitoringEvent } from './api'
import { monitoringMessage } from './monitoringMessage'
import { useResource } from './useResource'

const EVIDENCE_LIMIT = 100
const EVENT_PADDING_MS = 5 * 60 * 1000

function EvidenceSource<T>({ title, load, describe }: {
  title: string
  load: (signal: AbortSignal) => Promise<{ events: T[] }>
  describe: (event: T) => string
}) {
  const result = useResource(load, 0, 0)
  return <section className="panel">
    <h3>{title}</h3>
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
  </section>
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
  const start = isElasticsearchEvent ? eventTime - EVENT_PADDING_MS : Date.parse(incident.started_at ?? '')
  const end = isElasticsearchEvent ? eventTime + EVENT_PADDING_MS : Date.parse(incident.finished_at ?? '')
  const eventTimestamp = isElasticsearchEvent && Number.isFinite(eventTime)
    ? new Date(eventTime).toISOString()
    : undefined
  return <section className="incident-evidence" aria-label="Selected incident evidence">
    <h2>Evidence for {isElasticsearchEvent ? 'log event' : 'incident'} {incident.incident_id}</h2>
    {eventTimestamp && <p>Elasticsearch · <time dateTime={eventTimestamp}>{eventTimestamp}</time></p>}
    {incident.database && Number.isFinite(start) && Number.isFinite(end) && end >= start
      ? <EvidenceWindow database={incident.database} since={new Date(start).toISOString()} until={new Date(end).toISOString()} />
      : <p>Evidence unavailable because the database or incident window is missing or invalid.</p>}
  </section>
}

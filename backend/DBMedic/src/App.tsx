import { useCallback, useEffect, useRef, useState } from 'react'
import type { FormEvent } from 'react'
import { BenchmarkPanel } from './BenchmarkPanel'
import { PanelFeedback, type PanelStatus } from './PanelFeedback'
import { InvestigationPanel } from './InvestigationPanel'
import { IncidentEvidence } from './IncidentEvidence'
import { VerificationPanel } from './VerificationPanel'
import { api } from './api'
import type { Incident, LogEntry, MonitoringEvent } from './api'
import { monitoringMessage } from './monitoringMessage'
import { useResource } from './useResource'

// ─── Utilities ────────────────────────────────────────────────────────────────

function severity(value?: string | null) {
  const level = (value ?? '').toLowerCase()
  if (['error', 'critical', 'fatal'].includes(level)) return 'critical'
  if (['warn', 'warning'].includes(level)) return 'caution'
  if (['info', 'information'].includes(level)) return 'info'
  return 'muted'
}

function ts(raw?: string | null) {
  const date = raw ? new Date(raw) : null
  return date && Number.isFinite(date.getTime())
    ? date.toISOString().replace('T', ' ').replace(/\.\d+Z$/, ' UTC')
    : '—'
}

type Status = 'healthy' | 'checking' | 'check failed'
type View = 'dashboard' | 'elastic' | 'logs' | 'events' | 'incidents' | 'benchmarks'

// ─── Status dot ───────────────────────────────────────────────────────────────

function StatusDot({ status }: { status: Status }) {
  const cls = status === 'healthy' ? 'dot-ok' : status === 'checking' ? 'dot-loading' : 'dot-err'
  return <span className={`status-dot ${cls}`} aria-label={status} />
}

// ─── Severity chip ─────────────────────────────────────────────────────────────

function Chip({ level, label = level }: { level: ReturnType<typeof severity>; label?: string }) {
  return <span className={`chip chip-${level}`}>{label}</span>
}

// ─── Stat tile ────────────────────────────────────────────────────────────────

function StatTile({ label, value, sub, accent }: { label: string; value?: number; sub?: string; accent?: string }) {
  return (
    <div className={`stat-tile ${accent ? 'stat-tile--' + accent : ''}`}>
      <span className="stat-value">{value ?? '—'}</span>
      <span className="stat-label">{label}</span>
      {sub && <span className="stat-sub">{sub}</span>}
    </div>
  )
}

// ─── Log stream ───────────────────────────────────────────────────────────────

function LogStream({ logs, status, onBrowse }: {
  logs: LogEntry[]
  status: PanelStatus
  onBrowse?: (incident: Incident) => void
}) {
  const bottomRef = useRef<HTMLDivElement>(null)
  useEffect(() => {
    bottomRef.current?.scrollIntoView({ behavior: 'smooth' })
  }, [logs])

  return (
    <section className="panel log-panel">
      <header className="panel-header">
        <h2>PostgreSQL logs</h2>
        {status === 'loading' && <span className="loading-pill">fetching</span>}
      </header>
      <div className="log-scroll" role="log" aria-live="polite" aria-label="PostgreSQL log stream">
        <PanelFeedback status={status} empty={logs.length === 0}>No log entries in the last 24 hours.</PanelFeedback>
        {[...logs].reverse().map((row, i) => {
          const { database, timestamp, event: { id } } = row
          return (
            <div key={id ?? i} className={`log-row log-row--${severity(row.severity)}`}>
              <span className="log-ts">{ts(row.timestamp)}</span>
              <Chip level={severity(row.severity)} />
              <span className="log-msg">{row.error_message ?? 'No message recorded'}</span>
              {onBrowse && database && timestamp && id && (
                <button className="browser-btn log-evidence-btn" type="button" onClick={() => onBrowse({
                  incident_id: id, source: 'elasticsearch', database, timestamp,
                  normalized_incident: row.normalized_incident,
                })}>Browse evidence</button>
              )}
            </div>
          )
        })}
        <div ref={bottomRef} />
      </div>
    </section>
  )
}

// ─── Incidents feed ───────────────────────────────────────────────────────────

function incidentKey(incident: Incident) {
  return `${incident.source}:${incident.incident_id}`
}

function IncidentFeed({ incidents, status, onSelect, selection }: {
  incidents: Incident[]
  status: PanelStatus
  onSelect?: (incident: Incident) => void
  selection?: string
}) {
  return (
    <section className="panel incident-panel">
      <header className="panel-header">
        <h2>{onSelect ? 'Recent incidents' : 'Incidents'}</h2>
        {status === 'loading' && <span className="loading-pill">fetching</span>}
      </header>
      <PanelFeedback status={status} empty={incidents.length === 0}>No incidents recorded.</PanelFeedback>
      <ul className="incident-list">
        {incidents.map(inc => (
          <li key={incidentKey(inc)} className={`incident-row incident-row--${severity(inc.severity)}`}>
            <div className="incident-header-row">
              <Chip level={severity(inc.severity)} label={inc.severity ? undefined : 'Unrated'} />
              <span className="incident-ts">{ts(inc.started_at ?? inc.timestamp)}</span>
            </div>
            {inc.scenario && <p className="incident-scenario">{inc.scenario.replaceAll('-', ' ')}</p>}
            <p className="incident-msg">{inc.database ?? 'Database unknown'}</p>
            {inc.source === 'elasticsearch' && inc.error_message && (
              <p className="incident-msg">{inc.error_message}</p>
            )}
            {onSelect && (
              <button className="incident-select" type="button" aria-label={`View evidence for ${inc.incident_id}`}
                aria-pressed={selection === incidentKey(inc)}
                onClick={() => onSelect(inc)} />
            )}
            {inc.source && <span className="incident-source">{inc.source === 'fault_injection' ? 'Fault injection' : 'Elasticsearch'}</span>}
          </li>
        ))}
      </ul>
    </section>
  )
}

// ─── Monitoring events table ──────────────────────────────────────────────────

const DATASETS = [
  '', 'postgresql.activity', 'postgresql.bgwriter', 'postgresql.database', 'postgresql.log',
]

function EventsTable({ events, status, dataset, onDataset }: {
  events: MonitoringEvent[]; status: PanelStatus; dataset: string; onDataset: (dataset: string) => void
}) {
  return (
    <section className="panel events-panel">
      <header className="panel-header">
        <h2>Monitoring events</h2>
        <div className="panel-controls">
          <label htmlFor="dataset-filter" className="sr-only">Filter by dataset</label>
          <select
            id="dataset-filter"
            className="select"
            value={dataset}
            onChange={e => onDataset(e.target.value)}
          >
            {DATASETS.map(d => (
              <option key={d} value={d}>{d || 'All datasets'}</option>
            ))}
          </select>
          {status === 'loading' && <span className="loading-pill">fetching</span>}
        </div>
      </header>
      <PanelFeedback status={status} empty={events.length === 0}>No events in this dataset.</PanelFeedback>
      {events.length > 0 && (
        <div className="table-scroll">
          <table className="events-table" aria-label="Monitoring events">
            <thead>
              <tr>
                <th>Time</th>
                <th>Dataset</th>
                <th>Message</th>
              </tr>
            </thead>
            <tbody>
              {events.map((ev, i) => (
                <tr key={ev.id ?? i} className={`event-row event-row--${severity(ev.log?.level)}`}>
                  <td className="mono">{ts(ev['@timestamp'])}</td>
                  <td className="mono">{ev.data_stream?.dataset ?? ev.event?.dataset ?? '—'}</td>
                  <td>{monitoringMessage(ev) ?? '—'}</td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      )}
    </section>
  )
}

// ─── Agent pipeline sidebar section ───────────────────────────────────────────

const PIPELINE = [
  { id: 'detect', label: 'Detect incident' },
  { id: 'evidence', label: 'Gather evidence' },
  { id: 'investigate', label: 'Investigate root cause' },
  { id: 'propose', label: 'Propose remediation' },
  { id: 'sandbox', label: 'Test in sandbox' },
  { id: 'verify', label: 'Verify fix' },
  { id: 'deploy', label: 'Deploy to main DB' },
]

function AgentPipeline({ incidentCount }: { incidentCount: number }) {
  // Visual-only: shows the agent's conceptual loop
  const active = incidentCount > 0 ? 'detect' : null
  return (
    <div className="agent-pipeline">
      <p className="pipeline-title">Agent loop</p>
      <ol className="pipeline-steps" aria-label="AI agent investigation pipeline">
        {PIPELINE.map(step => (
          <li
            key={step.id}
            className={`pipeline-step ${active === step.id ? 'pipeline-step--active' : ''}`}
          >
            <span className="pipeline-step-label">{step.label}</span>
          </li>
        ))}
      </ol>
    </div>
  )
}

// ─── Elasticsearch / Kibana browser window ────────────────────────────────────

const ELASTIC_TABS = [
  { id: 'kibana-dbmedic', label: 'DBMedic dashboard', url: 'http://localhost:5601/app/dashboards#/view/dbmedic-postgresql-dashboard' },
  { id: 'kibana-visualize', label: 'Kibana visualize', url: 'http://localhost:5601/app/visualize' },
  { id: 'kibana-discover', label: 'Kibana discover', url: 'http://localhost:5601/app/discover' },
  { id: 'elastic', label: 'Elasticsearch', url: 'http://localhost:9200' },
]

function ElasticWindow() {
  const [activeTab, setActiveTab] = useState(ELASTIC_TABS[0].id)
  const [urlInput, setUrlInput] = useState(ELASTIC_TABS[0].url)
  const [frameSrc, setFrameSrc] = useState(ELASTIC_TABS[0].url)
  const [reloadKey, setReloadKey] = useState(0)

  function selectTab(tab: (typeof ELASTIC_TABS)[number]) {
    setActiveTab(tab.id)
    setUrlInput(tab.url)
    setFrameSrc(tab.url)
  }

  function handleNavigate(e: FormEvent<HTMLFormElement>) {
    e.preventDefault()
    const trimmed = urlInput.trim()
    if (trimmed) setFrameSrc(trimmed)
  }

  return (
    <section className="panel browser-window" aria-label="Elasticsearch browser window">
      <div className="browser-tabbar" role="tablist" aria-label="Elasticsearch views">
        <div className="browser-tabs">
          {ELASTIC_TABS.map(tab => (
            <button
              key={tab.id}
              role="tab"
              aria-selected={activeTab === tab.id}
              className={`browser-tab ${activeTab === tab.id ? 'browser-tab--active' : ''}`}
              onClick={() => selectTab(tab)}
            >
              <span className="browser-tab-dot" />
              {tab.label}
            </button>
          ))}
        </div>
        <span className="browser-hint">If blank, start Kibana (:5601) or open externally</span>
      </div>

      <form className="browser-toolbar" onSubmit={handleNavigate}>
        <button
          type="button"
          className="browser-btn"
          onClick={() => setReloadKey(k => k + 1)}
          title="Reload frame"
        >
          Reload
        </button>
        <label htmlFor="elastic-url" className="sr-only">Elasticsearch URL</label>
        <input
          id="elastic-url"
          className="browser-url"
          type="url"
          value={urlInput}
          onChange={e => setUrlInput(e.target.value)}
          spellCheck={false}
        />
        <button type="submit" className="browser-btn">Go</button>
        <a
          href={frameSrc}
          target="_blank"
          rel="noopener noreferrer"
          className="browser-btn browser-btn--link"
        >
          Open tab
        </a>
      </form>

      <div className="browser-viewport">
        <iframe
          key={`${frameSrc}-${reloadKey}`}
          src={frameSrc}
          title="Elasticsearch dashboard"
          className="browser-iframe"
          sandbox="allow-same-origin allow-scripts allow-forms allow-popups"
        />
      </div>
    </section>
  )
}

// ─── Sidebar nav ──────────────────────────────────────────────────────────────

function Sidebar({ view, onView, healthStatus, incidentCount }: {
  view: View; onView: (view: View) => void; healthStatus: Status; incidentCount: number
}) {
  const NAV: { id: View; label: string }[] = [
    { id: 'dashboard', label: 'Dashboard' },
    { id: 'elastic', label: 'Elasticsearch' },
    { id: 'logs', label: 'Logs' },
    { id: 'events', label: 'Events' },
    { id: 'incidents', label: 'Incidents' },
    { id: 'benchmarks', label: 'Benchmarks' },
  ]

  return (
    <aside className="sidebar" aria-label="Navigation">
      <div className="sidebar-brand">
        <span className="brand-mark">DB</span>
        <span className="brand-name">Medic</span>
      </div>

      <nav>
        <ul className="nav-list">
          {NAV.map(item => (
            <li key={item.id}>
              <button
                className={`nav-item ${view === item.id ? 'nav-item--active' : ''}`}
                onClick={() => onView(item.id)}
                aria-current={view === item.id ? 'page' : undefined}
              >
                {item.label}
                {item.id === 'incidents' && incidentCount > 0 && (
                  <span className="badge">{incidentCount}</span>
                )}
              </button>
            </li>
          ))}
        </ul>
      </nav>

      <div className="sidebar-footer">
        <div className="health-row">
          <StatusDot status={healthStatus} />
          <span className="health-label">API + Elasticsearch {healthStatus}</span>
        </div>
        <AgentPipeline incidentCount={incidentCount} />
      </div>
    </aside>
  )
}

// ─── Top bar ─────────────────────────────────────────────────────────────────

function Topbar({ live, onToggle, healthStatus }: { live: boolean; onToggle: () => void; healthStatus: Status }) {
  return (
    <header className="topbar" role="banner">
      <span className="topbar-title">
        <StatusDot status={healthStatus} />
        DBMedic
        <span className="topbar-sub">PostgreSQL self-healing</span>
      </span>
      <button
        className={`live-toggle ${live ? 'live-toggle--on' : ''}`}
        onClick={onToggle}
        aria-pressed={live}
      >
        {live ? 'Live' : 'Paused'}
      </button>
    </header>
  )
}

// ─── Dashboard summary ────────────────────────────────────────────────────────

function Dashboard({ logs, events, incidents, incStatus, logStatus, evStatus }: {
  logs: LogEntry[]; events: MonitoringEvent[]; incidents: Incident[]
  incStatus: PanelStatus; logStatus: PanelStatus; evStatus: PanelStatus
}) {
  const critical = incidents.filter(i => severity(i.severity) === 'critical').length
  // Fault-injection incidents carry no severity, so zero critical would be misleading.
  const unrated = incidents.filter(i => !i.severity).length
  const severitySummary = incidents.length > 0 && unrated === incidents.length
    ? 'severity not rated'
    : `${critical} critical${unrated ? `, ${unrated} unrated` : ''} in latest batch`
  return (
    <div className="dashboard-view">
      <h1>System health</h1>
      <div className="stat-row">
        <StatTile
          label="Incidents"
          value={incStatus === 'ready' ? incidents.length : undefined}
          sub={incStatus === 'ready' ? severitySummary : 'unavailable'}
          accent={critical > 0 ? 'critical' : undefined}
        />
        <StatTile
          label="Log entries"
          value={logStatus === 'ready' ? logs.length : undefined}
          sub="up to 100 in the last 24 h"
        />
        <StatTile
          label="Monitoring events"
          value={evStatus === 'ready' ? events.length : undefined}
          sub="up to 100 in the last 24 h"
        />
      </div>

      <div className="split-row">
        <IncidentFeed incidents={incidents.slice(0, 10)} status={incStatus} />
        <LogStream logs={logs.slice(0, 40)} status={logStatus} />
      </div>
    </div>
  )
}

// ─── App root ─────────────────────────────────────────────────────────────────

const REQUEST_LIMIT = 100
const loadHealth = (signal: AbortSignal) => api.health(signal)
const loadLogs = (signal: AbortSignal) => api.logs({ limit: REQUEST_LIMIT }, signal)
const loadEvents = (signal: AbortSignal) => api.events({ limit: REQUEST_LIMIT }, signal)
const loadIncidents = (signal: AbortSignal) => api.incidents({ since: new Date(Date.now() - 86400000).toISOString(), limit: REQUEST_LIMIT }, signal)

export default function App() {
  const [view, setView] = useState<View>('incidents')
  const [selected, setSelected] = useState<Incident>()
  const incidentDetails = useRef<HTMLElement>(null)
  const revealSelection = useRef(false)
  const [live, setLive] = useState(true)
  const [dataset, setDataset] = useState('')
  const [refresh, setRefresh] = useState(0)
  const [incidentRefresh, setIncidentRefresh] = useState(0)
  const [simulationMessage, setSimulationMessage] = useState('')
  const [simulating, setSimulating] = useState(false)
  const simulationPending = useRef(false)
  const [poll, setPoll] = useState(0)
  const loadSelectedEvents = useCallback(
    (signal: AbortSignal) => api.events({ limit: REQUEST_LIMIT, dataset }, signal),
    [dataset],
  )
  const health = useResource(loadHealth, refresh, poll)
  const logs = useResource(loadLogs, refresh, poll)
  const incidents = useResource(loadIncidents, refresh + incidentRefresh, poll)
  // Keep the overview independent of the filter on the dedicated events view.
  const events = useResource(dataset && view === 'events' ? loadSelectedEvents : loadEvents, refresh, poll)

  async function simulateIncident() {
    if (simulationPending.current) return
    simulationPending.current = true
    setSimulating(true)
    setSimulationMessage('Running the missing-index simulation…')
    try {
      const { incident_id } = await api.simulateMissingIndex()
      setIncidentRefresh(value => value + 1)
      setSimulationMessage(`Created missing-index incident ${incident_id}.`)
    } catch (error) {
      setSimulationMessage(error instanceof Error && error.name === 'Error'
        ? error.message
        : 'The simulation response was interrupted. Check the recent incidents before retrying.')
    } finally {
      simulationPending.current = false
      setSimulating(false)
    }
  }

  useEffect(() => {
    if (!live) return
    const id = setInterval(() => setPoll(value => value + 1), 15000)
    return () => clearInterval(id)
  }, [live])

  const healthStatus: Status = health.status === 'loading'
    ? 'checking'
    : health.status === 'ready' && health.data.status === 'healthy' ? 'healthy' : 'check failed'
  const logRows = logs.status === 'ready' ? logs.data.events : []
  const eventRows = events.status === 'ready' ? events.data.events : []
  const incidentRows = incidents.status === 'ready' ? incidents.data.incidents : []
  const selection = selected ? incidentKey(selected) : undefined

  const focusIncidentDetails = useCallback(() => {
    const details = incidentDetails.current
    details?.focus({ preventScroll: true })
    details?.scrollIntoView?.({ block: 'start' })
  }, [])

  useEffect(() => {
    if (!revealSelection.current || !incidentDetails.current) return
    revealSelection.current = false
    focusIncidentDetails()
  }, [selected, view, focusIncidentDetails])

  function showIncident(incident: Incident) {
    if (view === 'incidents' && selection === incidentKey(incident)) {
      focusIncidentDetails()
      return
    }
    revealSelection.current = true
    setSelected(incident)
    setView('incidents')
  }

  return (
    <div className="app-shell">
      <Topbar live={live} onToggle={() => setLive(l => !l)} healthStatus={healthStatus} />
      <div className="app-body">
        <Sidebar
          view={view}
          onView={setView}
          healthStatus={healthStatus}
          incidentCount={incidentRows.length}
        />
        <main className="main-content" id="main" tabIndex={-1}>
          {healthStatus === 'check failed' && (
            <section className="connection-error" role="alert">
              <p>Unable to confirm API and Elasticsearch availability. Check the API at http://127.0.0.1:8000 and Elasticsearch, then retry.</p>
              <button className="browser-btn" onClick={() => setRefresh(value => value + 1)}>Retry connection</button>
            </section>
          )}
          {view === 'dashboard' && (
            <Dashboard
              logs={logRows}
              events={eventRows}
              incidents={incidentRows}
              logStatus={logs.status}
              evStatus={events.status}
              incStatus={incidents.status}
            />
          )}
          {view === 'elastic' && (
            <div className="full-view">
              <h1>Elasticsearch</h1>
              <ElasticWindow />
            </div>
          )}
          {view === 'logs' && (
            <div className="full-view">
              <h1>PostgreSQL logs</h1>
              <LogStream logs={logRows} status={logs.status} onBrowse={showIncident} />
            </div>
          )}
          {view === 'events' && (
            <div className="full-view">
              <h1>Monitoring events</h1>
              <EventsTable
                events={eventRows}
                status={events.status}
                dataset={dataset}
                onDataset={setDataset}
              />
            </div>
          )}
          {view === 'incidents' && (
            <div className="full-view">
              <h1>Incidents</h1>
              <div className="page-toolbar">
                <button type="button" className="browser-btn" disabled={simulating} onClick={simulateIncident}>
                  Simulate missing-index incident
                </button>
                {simulationMessage && <p role="status">{simulationMessage}</p>}
              </div>
              <div className="incident-workspace">
              <div className="incident-sidebar">
                <IncidentFeed incidents={incidentRows} status={incidents.status}
                  selection={selection} onSelect={showIncident} />
                {incidents.status === 'ready' && incidents.data.count >= REQUEST_LIMIT && <p>Incident list limit reached.</p>}
              </div>
              {!selected && <p className="panel empty-state">Select an incident to investigate it and review its evidence.</p>}
              {selected && (
                <section key={selection} ref={incidentDetails} className="incident-evidence incident-details"
                  tabIndex={-1} aria-label="Selected incident details">
                  <header className="incident-heading">
                    <h2>{selected.scenario
                      ? `${selected.scenario[0].toUpperCase()}${selected.scenario.slice(1).replaceAll('-', ' ')} incident`
                      : 'PostgreSQL log event'}</h2>
                    <p>{ts(selected.started_at ?? selected.timestamp)} · database {selected.database ?? 'unknown'}</p>
                  </header>
                  <InvestigationPanel incident={selected.normalized_incident} />
                  <VerificationPanel incidentId={selected.incident_id}
                    supported={selected.source === 'fault_injection' && selected.scenario === 'missing-index'} />
                  <IncidentEvidence incident={selected} />
                </section>
              )}
              </div>
            </div>
          )}
          {view === 'benchmarks' && (
            <div className="full-view">
              <h1>Benchmarks</h1>
              <BenchmarkPanel />
            </div>
          )}
        </main>
      </div>
    </div>
  )
}

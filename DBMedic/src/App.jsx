import { useState, useEffect, useRef } from 'react'
import { api } from './api'

// ─── Utilities ────────────────────────────────────────────────────────────────

function severity(item) {
  const level = (item.level || item.severity || '').toLowerCase()
  if (['error', 'critical', 'fatal'].includes(level)) return 'critical'
  if (['warn', 'warning'].includes(level)) return 'caution'
  if (['info', 'information'].includes(level)) return 'info'
  return 'muted'
}

function ts(raw) {
  if (!raw) return '—'
  try {
    return new Date(raw).toLocaleTimeString('en-GB', { hour12: false })
  } catch {
    return raw
  }
}

function useInterval(fn, ms) {
  const ref = useRef(fn)
  useEffect(() => { ref.current = fn })
  useEffect(() => {
    const id = setInterval(() => ref.current(), ms)
    return () => clearInterval(id)
  }, [ms])
}

// ─── Status dot ───────────────────────────────────────────────────────────────

function StatusDot({ status }) {
  const cls = status === 'healthy' ? 'dot-ok' : status === 'checking' ? 'dot-loading' : 'dot-err'
  return <span className={`status-dot ${cls}`} aria-label={status} />
}

// ─── Severity chip ─────────────────────────────────────────────────────────────

function Chip({ level }) {
  return <span className={`chip chip-${level}`}>{level}</span>
}

// ─── Stat tile ────────────────────────────────────────────────────────────────

function StatTile({ label, value, sub, accent }) {
  return (
    <div className={`stat-tile ${accent ? 'stat-tile--' + accent : ''}`}>
      <span className="stat-value">{value ?? '—'}</span>
      <span className="stat-label">{label}</span>
      {sub && <span className="stat-sub">{sub}</span>}
    </div>
  )
}

// ─── Log stream ───────────────────────────────────────────────────────────────

function LogStream({ logs, loading }) {
  const bottomRef = useRef(null)
  useEffect(() => {
    bottomRef.current?.scrollIntoView({ behavior: 'smooth' })
  }, [logs])

  return (
    <section className="panel log-panel">
      <header className="panel-header">
        <h2>PostgreSQL logs</h2>
        {loading && <span className="loading-pill">fetching</span>}
      </header>
      <div className="log-scroll" role="log" aria-live="polite" aria-label="PostgreSQL log stream">
        {logs.length === 0 && !loading && (
          <p className="empty-state">No log entries in the last 24 hours.</p>
        )}
        {logs.map((row, i) => (
          <div key={i} className={`log-row log-row--${severity(row)}`}>
            <span className="log-ts">{ts(row.timestamp ?? row['@timestamp'])}</span>
            <Chip level={severity(row)} />
            <span className="log-msg">{row.message ?? row.msg ?? JSON.stringify(row)}</span>
          </div>
        ))}
        <div ref={bottomRef} />
      </div>
    </section>
  )
}

// ─── Incidents feed ───────────────────────────────────────────────────────────

function IncidentFeed({ incidents, loading }) {
  return (
    <section className="panel incident-panel">
      <header className="panel-header">
        <h2>Incidents</h2>
        {loading && <span className="loading-pill">fetching</span>}
      </header>
      {incidents.length === 0 && !loading && (
        <p className="empty-state">No incidents detected.</p>
      )}
      <ul className="incident-list">
        {incidents.map((inc, i) => (
          <li key={i} className={`incident-row incident-row--${severity(inc)}`}>
            <div className="incident-header-row">
              <Chip level={severity(inc)} />
              <span className="incident-ts">{ts(inc.timestamp ?? inc['@timestamp'])}</span>
            </div>
            <p className="incident-msg">{inc.message ?? inc.description ?? inc.type ?? JSON.stringify(inc)}</p>
            {inc.source && <span className="incident-source">{inc.source}</span>}
          </li>
        ))}
      </ul>
    </section>
  )
}

// ─── Monitoring events table ──────────────────────────────────────────────────

const DATASETS = [
  '', 'postgresql.activity', 'postgresql.bgwriter', 'postgresql.database',
  'postgresql.locks', 'postgresql.replication', 'postgresql.stat_statements'
]

function EventsTable({ events, loading, dataset, onDataset }) {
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
          {loading && <span className="loading-pill">fetching</span>}
        </div>
      </header>
      {events.length === 0 && !loading ? (
        <p className="empty-state">
          No events yet. Start the Elastic Agent to ship PostgreSQL metrics.
        </p>
      ) : (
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
                <tr key={i} className={`event-row event-row--${severity(ev)}`}>
                  <td className="mono">{ts(ev.timestamp ?? ev['@timestamp'])}</td>
                  <td className="mono">{ev.dataset ?? ev.data_stream?.dataset ?? '—'}</td>
                  <td>{ev.message ?? ev.msg ?? JSON.stringify(ev)}</td>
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

function AgentPipeline({ incidentCount }) {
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

function ElasticWindow({ full = false }) {
  const [activeTab, setActiveTab] = useState(ELASTIC_TABS[0].id)
  const [urlInput, setUrlInput] = useState(ELASTIC_TABS[0].url)
  const [frameSrc, setFrameSrc] = useState(ELASTIC_TABS[0].url)
  const [reloadKey, setReloadKey] = useState(0)

  function selectTab(tab) {
    setActiveTab(tab.id)
    setUrlInput(tab.url)
    setFrameSrc(tab.url)
  }

  function handleNavigate(e) {
    e.preventDefault()
    const trimmed = urlInput.trim()
    if (trimmed) setFrameSrc(trimmed)
  }

  return (
    <section className={`panel browser-window ${full ? 'browser-window--full' : ''}`} aria-label="Elasticsearch browser window">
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

function Sidebar({ view, onView, healthStatus, incidentCount }) {
  const NAV = [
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

function Topbar({ live, onToggle, healthStatus }) {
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

function Dashboard({ logs, events, incidents, incLoading, logLoading, evLoading }) {
  const critical = incidents.filter(i => severity(i) === 'critical').length
  return (
    <div className="dashboard-view">
      <h1>System health</h1>
      <div className="stat-row">
        <StatTile
          label="Incidents"
          value={incidents.length}
          sub={critical > 0 ? `${critical} critical` : 'none critical'}
          accent={critical > 0 ? 'critical' : undefined}
        />
        <StatTile
          label="Log entries"
          value={logs.length}
          sub="last 24 h"
        />
        <StatTile
          label="Monitoring events"
          value={events.length}
          sub="last 24 h"
        />
      </div>

      <div className="split-row">
        <IncidentFeed incidents={incidents.slice(0, 10)} loading={incLoading} />
        <LogStream logs={logs.slice(-40)} loading={logLoading} />
      </div>

      <ElasticWindow />
    </div>
  )
}

// ─── App root ─────────────────────────────────────────────────────────────────

export default function App() {
  const [view, setView] = useState('dashboard')
  const [live, setLive] = useState(true)
  const [healthStatus, setHealthStatus] = useState('checking')

  const [logs, setLogs] = useState([])
  const [events, setEvents] = useState([])
  const [incidents, setIncidents] = useState([])
  const [dataset, setDataset] = useState('')

  const [logLoading, setLogLoading] = useState(false)
  const [evLoading, setEvLoading] = useState(false)
  const [incLoading, setIncLoading] = useState(false)

  async function fetchAll() {
    // Health
    try {
      const h = await api.health()
      setHealthStatus(h.status === 'healthy' ? 'healthy' : 'check failed')
    } catch {
      setHealthStatus('check failed')
    }

    // Logs
    setLogLoading(true)
    try {
      const r = await api.logs({ limit: 100 })
      setLogs(Array.isArray(r) ? r : r.events ?? r.logs ?? r.data ?? [])
    } catch { setLogs([]) }
    finally { setLogLoading(false) }

    // Monitoring events
    setEvLoading(true)
    try {
      const params = { limit: 100 }
      if (dataset) params.dataset = dataset
      const r = await api.events(params)
      setEvents(Array.isArray(r) ? r : r.events ?? r.data ?? [])
    } catch { setEvents([]) }
    finally { setEvLoading(false) }

    // Incidents
    setIncLoading(true)
    try {
      const r = await api.incidents({ limit: 100 })
      setIncidents(Array.isArray(r) ? r : r.incidents ?? r.data ?? [])
    } catch { setIncidents([]) }
    finally { setIncLoading(false) }
  }

  useEffect(() => { fetchAll() }, [dataset])
  useInterval(() => { if (live) fetchAll() }, 15000)

  return (
    <div className="app-shell">
      <Topbar live={live} onToggle={() => setLive(l => !l)} healthStatus={healthStatus} />
      <div className="app-body">
        <Sidebar
          view={view}
          onView={setView}
          healthStatus={healthStatus}
          incidentCount={incidents.length}
        />
        <main className="main-content" id="main" tabIndex={-1}>
          {healthStatus === 'check failed' && (
            <section className="connection-error" role="alert">
              <p>Unable to confirm API and Elasticsearch availability. Check the API at http://127.0.0.1:8000 and Elasticsearch, then retry.</p>
              <button className="browser-btn" onClick={fetchAll}>Retry connection</button>
            </section>
          )}
          {view === 'dashboard' && (
            <Dashboard
              logs={logs}
              events={events}
              incidents={incidents}
              logLoading={logLoading}
              evLoading={evLoading}
              incLoading={incLoading}
            />
          )}
          {view === 'elastic' && (
            <div className="full-view">
              <h1>Elasticsearch</h1>
              <ElasticWindow full />
            </div>
          )}
          {view === 'logs' && (
            <div className="full-view">
              <h1>PostgreSQL logs</h1>
              <LogStream logs={logs} loading={logLoading} />
            </div>
          )}
          {view === 'events' && (
            <div className="full-view">
              <h1>Monitoring events</h1>
              <EventsTable
                events={events}
                loading={evLoading}
                dataset={dataset}
                onDataset={setDataset}
              />
            </div>
          )}
          {view === 'incidents' && (
            <div className="full-view">
              <h1>Incidents</h1>
              <IncidentFeed incidents={incidents} loading={incLoading} />
            </div>
          )}
          {view === 'benchmarks' && (
            <div className="full-view">
              <h1>Benchmarks</h1>
              <section className="panel">
                <p className="empty-state">Benchmark comparisons are not available yet.</p>
              </section>
            </div>
          )}
        </main>
      </div>
    </div>
  )
}

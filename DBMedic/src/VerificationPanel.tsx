import { useEffect, useRef, useState } from 'react'

type Measurement = {
  plan: { 'Node Type': string }
  execution_time_ms: number
  buffers: number
}

type VerificationReport = {
  verification_id: string
  incident_id: string
  status: 'verified' | 'rejected'
  success: boolean
  reason: string | null
  before: Measurement | null
  after: Measurement | null
  performance: { improved?: boolean; change_percent?: number; index_used?: boolean } | null
  correctness: { data_unchanged?: boolean; workload_rows_unchanged?: boolean; query_succeeded?: boolean } | null
  sql_committed: boolean
  sql_rolled_back: boolean
  created_at: string
}

function isRecord(value: unknown): value is Record<string, unknown> {
  return typeof value === 'object' && value !== null && !Array.isArray(value)
}

function isMeasurement(value: unknown): value is Measurement {
  return isRecord(value) && isRecord(value.plan)
    && typeof value.plan['Node Type'] === 'string'
    && typeof value.execution_time_ms === 'number' && Number.isFinite(value.execution_time_ms)
    && typeof value.buffers === 'number' && Number.isFinite(value.buffers)
}

function isPerformance(value: unknown) {
  return value === null || (isRecord(value)
    && typeof value.improved === 'boolean'
    && typeof value.index_used === 'boolean'
    && typeof value.change_percent === 'number'
    && Number.isFinite(value.change_percent))
}

function isCorrectness(value: unknown) {
  return value === null || (isRecord(value)
    && typeof value.data_unchanged === 'boolean'
    && typeof value.workload_rows_unchanged === 'boolean'
    && typeof value.query_succeeded === 'boolean')
}

function parseReport(value: unknown): VerificationReport {
  if (!isRecord(value)
    || typeof value.verification_id !== 'string'
    || typeof value.incident_id !== 'string'
    || !(value.status === 'verified' || value.status === 'rejected')
    || typeof value.success !== 'boolean'
    || !(typeof value.reason === 'string' || value.reason === null)
    || !(value.before === null || isMeasurement(value.before))
    || !(value.after === null || isMeasurement(value.after))
    || !isPerformance(value.performance)
    || !isCorrectness(value.correctness)
    || typeof value.sql_committed !== 'boolean'
    || typeof value.sql_rolled_back !== 'boolean'
    || typeof value.created_at !== 'string') {
    throw new Error('This file is not a valid sandbox verification report.')
  }
  const report = value as unknown as VerificationReport
  if (report.success !== (report.status === 'verified')
    || (report.sql_committed && report.sql_rolled_back)
    || (report.status === 'rejected' && report.sql_committed)) {
    throw new Error('The verification report contains inconsistent status or transaction fields.')
  }
  if (report.status === 'verified'
    && (!report.sql_committed || report.sql_rolled_back
      || !report.before || !report.after
      || !report.performance?.improved || !report.performance.index_used
      || !report.correctness?.data_unchanged || !report.correctness.workload_rows_unchanged
      || !report.correctness.query_succeeded)) {
    throw new Error('A verified report must show passing checks and a committed sandbox change.')
  }
  return report
}

function CheckRow({ label, value }: { label: string; value: boolean | undefined }) {
  return <li>{label}: {value === undefined ? 'Not measured' : value ? 'Passed' : 'Failed'}</li>
}

function MeasurementTable({ before, after }: { before: Measurement | null; after: Measurement | null }) {
  const show = (measurement: Measurement | null, field: 'Node Type' | 'execution_time_ms' | 'buffers') => {
    if (!measurement) return 'Not measured'
    if (field === 'Node Type') return measurement.plan[field]
    return field === 'execution_time_ms'
      ? `${measurement[field].toFixed(3)} ms`
      : measurement[field].toLocaleString()
  }
  return <div className="verification-table-wrap"><table className="verification-table">
    <thead><tr><th scope="col">Measurement</th><th scope="col">Before</th><th scope="col">After</th></tr></thead>
    <tbody>
      <tr><th scope="row">Query plan</th><td>{show(before, 'Node Type')}</td><td>{show(after, 'Node Type')}</td></tr>
      <tr><th scope="row">Median query time</th><td>{show(before, 'execution_time_ms')}</td><td>{show(after, 'execution_time_ms')}</td></tr>
          <tr><th scope="row">Shared buffer hits + reads</th><td>{show(before, 'buffers')}</td><td>{show(after, 'buffers')}</td></tr>
    </tbody>
  </table></div>
}

export function VerificationPanel({ incidentId, supported }: { incidentId: string; supported: boolean }) {
  const inputRef = useRef<HTMLInputElement>(null)
  const latestImport = useRef(0)
  const [report, setReport] = useState<VerificationReport | null>(null)
  const [error, setError] = useState<string | null>(null)
  const [loading, setLoading] = useState(false)

  useEffect(() => () => {
    latestImport.current += 1
  }, [])

  async function loadFile(file?: File) {
    if (!file) return
    const importId = ++latestImport.current
    setLoading(true)
    setError(null)
    try {
      const parsed = parseReport(JSON.parse(await file.text()))
      if (parsed.incident_id !== incidentId) throw new Error('This report belongs to a different incident.')
      if (latestImport.current === importId) setReport(parsed)
    } catch (cause) {
      if (latestImport.current === importId) {
        setReport(null)
        setError(cause instanceof Error ? cause.message : 'Could not read this verification report.')
      }
    } finally {
      if (latestImport.current === importId) setLoading(false)
    }
  }

  return <section className="panel verification-panel" aria-label="Sandbox verification">
    <h2>Sandbox verification</h2>
    {!supported ? <p>Verification reports are currently available for missing-index incidents.</p> : <>
      <p>Import the JSON report saved by the sandbox verifier for this incident.</p>
      <input ref={inputRef} className="verification-file-input" type="file" accept="application/json,.json"
        tabIndex={-1} aria-label="Choose verification report" onChange={event => {
          void loadFile(event.currentTarget.files?.[0])
          event.currentTarget.value = ''
        }} />
      <button className="browser-btn" type="button" onClick={() => inputRef.current?.click()}>
        Import verification report
      </button>
      {loading && <p role="status">Reading verification report…</p>}
      {error && <p role="alert">{error}</p>}
      {!report && !error && <p>No verification report loaded.</p>}
      {report && <div aria-live="polite">
        <h3>{report.status === 'verified' ? 'Verification passed' : 'Verification rejected'}</h3>
        <p>{report.reason || (report.success ? 'Sandbox checks passed.' : 'The candidate fix was rejected.')}</p>
        <p>Created {report.created_at} · Verification {report.verification_id}</p>
        <p>SQL {report.sql_committed ? 'committed' : report.sql_rolled_back ? 'rolled back' : 'not committed'}</p>
        <MeasurementTable before={report.before} after={report.after} />
        <h4>Performance</h4><ul>
          <CheckRow label="Query improved" value={report.performance?.improved} />
          <CheckRow label="Index used" value={report.performance?.index_used} />
        </ul>
        <p>Query time change: {report.performance?.change_percent == null ? 'Not measured' : `${report.performance.change_percent}%`}</p>
        <h4>Correctness</h4><ul>
          <CheckRow label="Data unchanged" value={report.correctness?.data_unchanged} />
          <CheckRow label="Lookup rows unchanged" value={report.correctness?.workload_rows_unchanged} />
          <CheckRow label="Query succeeded" value={report.correctness?.query_succeeded} />
        </ul>
      </div>}
    </>}
  </section>
}

import { useEffect, useRef, useState } from 'react'
import {
  investigate, type InvestigationResult, type ProgressEvent, type PublicIncident, type TraceEntry,
} from './investigationApi'

type LiveCall = { tool: string; startedAt: number; entry?: TraceEntry }
type Progress = { calls: LiveCall[]; reporting: boolean }

const NO_PROGRESS: Progress = { calls: [], reporting: false }

function advance(progress: Progress, event: ProgressEvent): Progress {
  if (event.type === 'report_started') return { ...progress, reporting: true }
  const calls = [...progress.calls]
  calls[event.index] = event.type === 'tool_started'
    ? { tool: event.tool, startedAt: Date.now() }
    : { tool: event.entry.tool, startedAt: calls[event.index]?.startedAt ?? Date.now(), entry: event.entry }
  return { ...progress, calls }
}

function traceText({ tool, outcome, latency_ms }: TraceEntry) {
  return `${tool} · ${outcome}${latency_ms != null ? ` · ${latency_ms} ms` : ''}`
}

function Elapsed({ since }: { since: number }) {
  const [now, setNow] = useState(since)
  useEffect(() => {
    const id = setInterval(() => setNow(Date.now()), 1000)
    return () => clearInterval(id)
  }, [])
  // The seconds tick is visual. Announcing each one would flood a screen reader.
  return <span aria-hidden="true"> · {Math.max(0, Math.floor((now - since) / 1000))} s</span>
}

function LiveProgress({ progress, pending }: { progress: Progress; pending: boolean }) {
  const { calls, reporting } = progress
  const running = calls.some(call => !call.entry)
  return <>
    {pending && <p role="status" className="investigation-activity">
      {reporting ? 'Preparing the final report…'
        : running ? 'Running a diagnostic…'
          : calls.length ? 'Choosing the next step…'
            : 'Starting the investigation. This may take up to two minutes.'}
    </p>}
    {calls.length > 0 && <>
      <h3>Tool calls</h3>
      <ol className="tool-calls" aria-label="Tool calls in progress">{calls.map((call, index) => <li key={index}
        data-outcome={call.entry?.outcome ?? (pending ? 'running' : 'interrupted')}>
        {call.entry ? traceText(call.entry)
          : <>{call.tool} · {pending ? <>running<Elapsed since={call.startedAt} /></> : 'no result received'}</>}
      </li>)}</ol>
    </>}
  </>
}

type RunState =
  | { status: 'idle' | 'pending' }
  | { status: 'failed'; message: string }
  | { status: 'complete'; result: InvestigationResult }

function TextList({ title, items }: { title: string; items: string[] }) {
  if (!items.length) return null
  return <>
    <h4>{title}</h4>
    <ul>{items.map((item, index) => <li key={index}>{item}</li>)}</ul>
  </>
}

function downloadInvestigation(result: InvestigationResult) {
  const payload = new Blob([JSON.stringify(result, null, 2)], { type: 'application/json' })
  const url = URL.createObjectURL(payload)
  const link = document.createElement('a')
  const incidentId = result.report.incident_id.replace(/[^a-z0-9_-]/gi, '-')
  link.href = url
  link.download = `dbmedic-investigation-${incidentId}.json`
  document.body.append(link)
  link.click()
  link.remove()
  window.setTimeout(() => URL.revokeObjectURL(url), 0)
}

function InvestigationReport({ result }: { result: InvestigationResult }) {
  const { report, evidence, trace, completion_reason, mode } = result
  const [citation, setCitation] = useState<string>()
  const observationRef = useRef<HTMLElement>(null)
  const observation = citation && Object.hasOwn(evidence, citation) ? evidence[citation] : undefined

  useEffect(() => {
    if (citation) observationRef.current?.focus()
  }, [citation])

  function evidenceLink(id: string) {
    if (!Object.hasOwn(evidence, id)) return <span>Unresolved evidence: {id}</span>
    return <button type="button" className="browser-btn" onClick={() => {
      if (id === citation) observationRef.current?.focus()
      else setCitation(id)
    }}>View evidence {id}</button>
  }

  return <>
    <h3>Investigation result</h3>
    <div className="result-summary" data-status={report.status}>
      <div className="result-facts">
        <p role="status" className="result-status">{`Status: ${report.status}`}</p>
        {mode === 'offline' && <p><strong>Offline replay</strong></p>}
        {report.confidence && <p>Confidence: {report.confidence}</p>}
      </div>
      {report.root_cause_hypothesis && <p className="result-cause">{report.root_cause_hypothesis}</p>}
      <p className="result-note">{completion_reason}</p>
    </div>
    <TextList title="Alternative explanations" items={report.alternative_explanations} />
    <TextList title="Missing evidence" items={report.missing_evidence} />
    {report.supporting_evidence_ids.length > 0 && <>
      <h4>Supporting evidence</h4>
      <ul>{report.supporting_evidence_ids.map((id, index) => <li key={index}>{evidenceLink(id)}</li>)}</ul>
    </>}
    {trace.length > 0 && <>
      <h4>Tool calls</h4>
      <ol className="tool-calls" aria-label="Tool calls">{trace.map((entry, index) => <li key={index} data-outcome={entry.outcome}>
        {traceText(entry)}
        {entry.evidence_id && <> · {evidenceLink(entry.evidence_id)}</>}
      </li>)}</ol>
    </>}
    {observation && <article tabIndex={-1} ref={observationRef} aria-label={`Evidence ${citation}`}>
      <h4>Evidence {citation}</h4>
      <p>{observation.source} · {observation.target} · {observation.captured_at}</p>
      {observation.truncated && <p>The tool returned a truncated observation.</p>}
      <pre>{JSON.stringify(observation.data, null, 2)}</pre>
    </article>}
    {report.remediation && <>
      <h4>Recommended remediation</h4>
      <button type="button" className="browser-btn" onClick={() => downloadInvestigation(result)}>
        Download investigation JSON
      </button>
      <p>{report.remediation.action}</p>
      <p>{report.remediation.rationale}</p>
      {report.remediation.sql && <pre>{report.remediation.sql}</pre>}
      <TextList title="Prerequisites" items={report.remediation.prerequisites} />
      <TextList title="Risks" items={report.remediation.risks} />
      <TextList title="Verification steps" items={report.remediation.verification_steps} />
    </>}
  </>
}

export function InvestigationPanel({ incident }: { incident?: PublicIncident | null }) {
  const [run, setRun] = useState<RunState>({ status: 'idle' })
  const [progress, setProgress] = useState(NO_PROGRESS)
  const activeRequest = useRef<AbortController | null>(null)

  useEffect(() => () => activeRequest.current?.abort(), [])

  async function start() {
    if (!incident || activeRequest.current) return
    const request = new AbortController()
    activeRequest.current = request
    setRun({ status: 'pending' })
    setProgress(NO_PROGRESS)
    try {
      const result = await investigate(incident, request.signal,
        event => setProgress(current => advance(current, event)))
      if (!request.signal.aborted) setRun({ status: 'complete', result })
    } catch (error) {
      if (!request.signal.aborted) {
        setRun({ status: 'failed', message: error instanceof Error ? error.message : 'The investigation failed.' })
      }
    } finally {
      activeRequest.current = null
    }
  }

  return <section className="panel investigation-panel" aria-label="Investigation">
    <div className="investigation-header">
      <div>
        <h2>Investigation</h2>
        <p>Runs read-only diagnostics, then suggests a cause and a fix. It changes nothing.</p>
      </div>
      <button type="button" className={run.status === 'complete' ? 'browser-btn' : 'primary-btn'}
        disabled={!incident || run.status === 'pending'} onClick={start}>
        {run.status === 'pending' ? 'Investigating…'
          : run.status === 'failed' ? 'Retry investigation'
            : run.status === 'complete' ? 'Investigate again' : 'Investigate'}
      </button>
    </div>
    {!incident && <p>This record is missing information required for an investigation.</p>}
    {(run.status === 'pending' || run.status === 'failed') &&
      <LiveProgress progress={progress} pending={run.status === 'pending'} />}
    {run.status === 'failed' && <p role="alert" className="investigation-error">{run.message}</p>}
    {run.status === 'complete' && <InvestigationReport result={run.result} />}
  </section>
}

import { useEffect, useRef, useState } from 'react'
import { investigate, type InvestigationResult, type PublicIncident } from './investigationApi'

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
  const { report, evidence, trace, completion_reason } = result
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
    <p role="status">Status: {report.status}</p>
    {report.root_cause_hypothesis && <p>{report.root_cause_hypothesis}</p>}
    {report.confidence && <p>Confidence: {report.confidence}</p>}
    <p>{completion_reason}</p>
    <TextList title="Alternative explanations" items={report.alternative_explanations} />
    <TextList title="Missing evidence" items={report.missing_evidence} />
    {report.supporting_evidence_ids.length > 0 && <>
      <h4>Supporting evidence</h4>
      <ul>{report.supporting_evidence_ids.map((id, index) => <li key={index}>{evidenceLink(id)}</li>)}</ul>
    </>}
    {trace.length > 0 && <>
      <h4>Tool calls</h4>
      <ol aria-label="Tool calls">{trace.map((entry, index) => <li key={index}>
        {entry.tool} · {entry.outcome}{entry.latency_ms != null && ` · ${entry.latency_ms} ms`}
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
  const activeRequest = useRef<AbortController | null>(null)

  useEffect(() => () => activeRequest.current?.abort(), [])

  async function start() {
    if (!incident || activeRequest.current) return
    const request = new AbortController()
    activeRequest.current = request
    setRun({ status: 'pending' })
    try {
      const result = await investigate(incident, request.signal)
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
    <h2>Investigation</h2>
    {!incident && <p>This record is missing information required for an investigation.</p>}
    <button type="button" className="browser-btn" disabled={!incident || run.status === 'pending'} onClick={start}>
      {run.status === 'failed' ? 'Retry investigation' : 'Investigate'}
    </button>
    {run.status === 'pending' && <p role="status">Investigation in progress. This may take up to two minutes.</p>}
    {run.status === 'failed' && <p role="alert">{run.message}</p>}
    {run.status === 'complete' && <InvestigationReport result={run.result} />}
  </section>
}

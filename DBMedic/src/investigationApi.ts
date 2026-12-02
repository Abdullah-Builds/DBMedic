import { logEventWindow } from './logEventWindow'

type EvidenceReference = { source: string; source_id: string }
type Observation = { description: string; provenance: EvidenceReference }

export type PublicIncident = {
  incident_id: string
  source: 'fault_injection' | 'elasticsearch'
  database: string
  window: { start: string; end: string | null }
  severity: string | null
  impact: Observation | null
  symptoms: Observation[]
  workload_run_id: string | null
  evidence: EvidenceReference[]
}

type Remediation = {
  action: string
  rationale: string
  sql?: string | null
  prerequisites: string[]
  risks: string[]
  verification_steps: string[]
}

export type TraceEntry = { tool: string; outcome: string; latency_ms?: number; evidence_id?: string | null }

export type ProgressEvent =
  | { type: 'tool_started'; index: number; tool: string }
  | { type: 'tool_finished'; index: number; entry: TraceEntry }
  | { type: 'report_started' }

type StreamEvent = ProgressEvent
  | { type: 'result'; result: InvestigationResult }
  | { type: 'error'; status: number; detail?: unknown }

export type InvestigationResult = {
  report: {
    investigation_id: string
    incident_id: string
    status: 'diagnosed' | 'partial' | 'inconclusive'
    root_cause_hypothesis: string | null
    confidence: 'low' | 'medium' | 'high' | null
    supporting_evidence_ids: string[]
    alternative_explanations: string[]
    missing_evidence: string[]
    remediation: Remediation | null
  }
  evidence: Record<string, {
    source: 'postgresql' | 'elasticsearch'
    target: string
    captured_at: string
    truncated: boolean
    data: Record<string, unknown>
  }>
  trace: TraceEntry[]
  completion_reason: string
  mode?: 'live' | 'offline'
}

function diagnosticToken(value: unknown) {
  return typeof value === 'string' && /^[\w.[\]-]{1,128}$/.test(value) ? value : undefined
}

function failureMessage(status: number, body: unknown) {
  if (status === 502) {
    const detail = (body as { detail?: { rejected_parameter?: unknown; request_id?: unknown } } | null)?.detail
    const parameter = diagnosticToken(detail?.rejected_parameter)
    const requestId = diagnosticToken(detail?.request_id)
    return [
      'The model provider rejected the investigation request.',
      parameter && `Rejected parameter: ${parameter}.`,
      requestId && `Request ID: ${requestId}.`,
    ].filter(Boolean).join(' ')
  }
  if (status === 422) return 'The backend rejected the incident details or database.'
  if (status === 503) return 'The investigation service is unavailable.'
  return 'The investigation request failed.'
}

async function* readEvents(body: ReadableStream<Uint8Array>): AsyncGenerator<StreamEvent> {
  const reader = body.getReader()
  const decoder = new TextDecoder()
  let buffer = ''
  try {
    while (true) {
      const { done, value } = await reader.read()
      buffer += decoder.decode(value, { stream: !done })
      const lines = buffer.split('\n')
      buffer = done ? '' : lines.pop() ?? ''
      // Blank lines keep the connection open while the model is thinking.
      for (const line of lines) if (line.trim()) yield JSON.parse(line) as StreamEvent
      if (done) return
    }
  } finally {
    void reader.cancel().catch(() => {})
  }
}

export async function investigate(
  incident: PublicIncident,
  signal: AbortSignal,
  onProgress: (event: ProgressEvent) => void,
): Promise<InvestigationResult> {
  const window = incident.source === 'elasticsearch' ? logEventWindow(incident.window.start) : undefined
  const timeout = AbortSignal.timeout(135_000)
  try {
    const response = await fetch('/api/v1/investigations/stream', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ incident: window ? { ...incident, window } : incident }),
      signal: AbortSignal.any([signal, timeout]),
    })
    if (!response.ok) {
      throw new InvestigationRequestError(failureMessage(response.status, await response.json().catch(() => null)))
    }
    if (!response.body) throw new Error('Missing response body')
    for await (const event of readEvents(response.body)) {
      if (event.type === 'result') return event.result
      if (event.type === 'error') throw new InvestigationRequestError(failureMessage(event.status, event))
      if (!signal.aborted) onProgress(event)
    }
    throw new Error('The stream ended without a result')
  } catch (error) {
    if (signal.aborted || error instanceof InvestigationRequestError) throw error
    throw new InvestigationRequestError(timeout.aborted
      ? 'The investigation did not respond in time.'
      : 'Could not receive an investigation report. Check the API connection.')
  }
}

class InvestigationRequestError extends Error {}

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
  trace: { tool: string; outcome: string; latency_ms?: number; evidence_id?: string | null }[]
  completion_reason: string
}

function diagnosticToken(value: unknown) {
  return typeof value === 'string' && /^[\w.[\]-]{1,128}$/.test(value) ? value : undefined
}

async function failureMessage(response: Response) {
  if (response.status === 502) {
    const body = await response.json().catch(() => null)
    const parameter = diagnosticToken(body?.detail?.rejected_parameter)
    const requestId = diagnosticToken(body?.detail?.request_id)
    return [
      'The model provider rejected the investigation request.',
      parameter && `Rejected parameter: ${parameter}.`,
      requestId && `Request ID: ${requestId}.`,
    ].filter(Boolean).join(' ')
  }
  if (response.status === 422) return 'The backend rejected the incident details or database.'
  if (response.status === 503) return 'The investigation service is unavailable.'
  return 'The investigation request failed.'
}

export async function investigate(incident: PublicIncident, signal: AbortSignal): Promise<InvestigationResult> {
  const window = incident.source === 'elasticsearch' ? logEventWindow(incident.window.start) : undefined
  const timeout = AbortSignal.timeout(135_000)
  try {
    const response = await fetch('/api/v1/investigations', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ incident: window ? { ...incident, window } : incident }),
      signal: AbortSignal.any([signal, timeout]),
    })
    if (!response.ok) throw new InvestigationRequestError(await failureMessage(response))
    return await response.json() as InvestigationResult
  } catch (error) {
    if (signal.aborted || error instanceof InvestigationRequestError) throw error
    throw new InvestigationRequestError(timeout.aborted
      ? 'The investigation did not respond in time.'
      : 'Could not receive an investigation report. Check the API connection.')
  }
}

class InvestigationRequestError extends Error {}

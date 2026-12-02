// @vitest-environment jsdom
import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react'
import { afterEach, expect, it, vi } from 'vitest'
import { InvestigationPanel } from './InvestigationPanel'

afterEach(() => {
  cleanup()
  vi.unstubAllGlobals()
})

it('reports provider rejection safely and retries only on request', async () => {
  const request = vi.fn()
    .mockResolvedValueOnce(Response.json({
      detail: { message: 'private provider body', request_id: 'req-1', rejected_parameter: 'response_format' },
    }, { status: 502 }))
    .mockResolvedValueOnce(Response.json({
      report: {
        status: 'inconclusive', supporting_evidence_ids: [], alternative_explanations: [], missing_evidence: [],
      },
      evidence: {}, trace: [], completion_reason: 'No evidence confirmed a cause.',
    }))
  vi.stubGlobal('fetch', request)
  render(<InvestigationPanel incident={{ incident_id: 'incident' }} />)
  fireEvent.click(screen.getByRole('button', { name: 'Investigate' }))
  const error = await screen.findByRole('alert')
  expect(error.textContent).toContain('response_format')
  expect(error.textContent).toContain('req-1')
  expect(error.textContent).not.toContain('private provider body')
  expect(request).toHaveBeenCalledTimes(1)
  fireEvent.click(screen.getByRole('button', { name: 'Retry investigation' }))
  expect(await screen.findByText('Status: inconclusive')).toBeTruthy()
  expect(request).toHaveBeenCalledTimes(2)
})

it('opens supporting observations and explains a diagnosed result', async () => {
  const createObjectURL = vi.fn(() => 'blob:investigation')
  const revokeObjectURL = vi.fn()
  const downloadClick = vi.spyOn(HTMLAnchorElement.prototype, 'click').mockImplementation(() => {})
  vi.stubGlobal('URL', { createObjectURL, revokeObjectURL })
  vi.stubGlobal('fetch', vi.fn().mockResolvedValue(Response.json({
    report: {
      investigation_id: 'investigation-1', incident_id: 'incident',
      status: 'diagnosed', root_cause_hypothesis: 'Blocking transaction', confidence: 'high',
      supporting_evidence_ids: ['obs-1', 'absent'],
      alternative_explanations: [], missing_evidence: [],
      remediation: {
        action: 'Shorten the transaction', rationale: 'Release locks sooner',
        prerequisites: ['Review the transaction'], risks: ['Retry conflicts'],
        verification_steps: ['Check lock wait time'],
      },
    },
    evidence: { 'obs-1': {
      source: 'postgresql', target: 'postgres', captured_at: '2026-01-01T00:00:00Z',
      data: { wait: 'lock' },
    } },
    trace: [
      { tool: 'inspect_locks', outcome: 'ok', latency_ms: 12, evidence_id: 'obs-1' },
      { tool: 'inspect_plan', outcome: 'unavailable' },
    ],
    completion_reason: 'Collected evidence',
  })))
  render(<InvestigationPanel incident={{ incident_id: 'incident' }} />)
  fireEvent.click(screen.getByRole('button', { name: 'Investigate' }))
  expect(await screen.findByText('Status: diagnosed')).toBeTruthy()
  expect(screen.getByText('Unresolved evidence: absent')).toBeTruthy()
  const tools = screen.getByRole('list', { name: 'Tool calls' })
  expect(tools.textContent).toContain('inspect_locks · ok · 12 ms')
  expect(tools.textContent).toContain('inspect_plan · unavailable')
  fireEvent.click(screen.getAllByRole('button', { name: 'View evidence obs-1' })[0])
  expect(document.activeElement).toBe(screen.getByRole('article', { name: 'Evidence obs-1' }))
  expect(screen.getByText('Review the transaction')).toBeTruthy()
  expect(screen.getByText('Retry conflicts')).toBeTruthy()
  expect(screen.getByText('Check lock wait time')).toBeTruthy()
  fireEvent.click(screen.getByRole('button', { name: 'Download investigation JSON' }))
  expect(createObjectURL).toHaveBeenCalledOnce()
  expect(downloadClick).toHaveBeenCalledOnce()
  await waitFor(() => expect(revokeObjectURL).toHaveBeenCalledWith('blob:investigation'))
})

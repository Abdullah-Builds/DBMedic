// @vitest-environment jsdom
import { act, cleanup, fireEvent, render, screen } from '@testing-library/react'
import { afterEach, expect, it } from 'vitest'
import { VerificationPanel } from './VerificationPanel'

afterEach(cleanup)

const passingReport = {
  verification_id: 'verification-1',
  incident_id: 'incident-1',
  status: 'verified',
  success: true,
  reason: 'All sandbox checks passed',
  before: { plan: { 'Node Type': 'Seq Scan' }, execution_time_ms: 1.25, buffers: 12 },
  after: { plan: { 'Node Type': 'Index Scan' }, execution_time_ms: 0.25, buffers: 3 },
  performance: { improved: true, change_percent: -80, index_used: true },
  correctness: { data_unchanged: true, workload_rows_unchanged: true, query_succeeded: true },
  sql_committed: true,
  sql_rolled_back: false,
  created_at: '2026-12-02T10:00:00Z',
}

function reportFile(report, name = 'verification.json') {
  const file = new File([], name, { type: 'application/json' })
  Object.defineProperty(file, 'text', { value: () => Promise.resolve(JSON.stringify(report)) })
  return file
}

function chooseReport(file) {
  fireEvent.change(screen.getByLabelText('Choose verification report'), {
    target: { files: [file] },
  })
}

it('shows valid before and after verification results', async () => {
  render(<VerificationPanel incidentId="incident-1" supported />)
  chooseReport(reportFile(passingReport))

  expect(await screen.findByRole('heading', { name: 'Verification passed' })).toBeTruthy()
  expect(screen.getByText('Shared buffer hits + reads')).toBeTruthy()
  expect(screen.getByText('Index Scan')).toBeTruthy()
  expect(screen.getByText('SQL committed')).toBeTruthy()
})

it('allows rejected reports that stopped before collecting measurements', async () => {
  const rejected = {
    ...passingReport,
    status: 'rejected',
    success: false,
    reason: 'Original sequential-scan symptom is not present',
    before: null,
    after: null,
    performance: null,
    correctness: null,
    sql_committed: false,
  }
  render(<VerificationPanel incidentId="incident-1" supported />)
  chooseReport(reportFile(rejected))

  expect(await screen.findByRole('heading', { name: 'Verification rejected' })).toBeTruthy()
  expect(screen.getAllByText('Not measured').length).toBeGreaterThan(0)
})

it('rejects mismatched incidents and malformed statuses', async () => {
  render(<VerificationPanel incidentId="incident-1" supported />)
  chooseReport(reportFile({ ...passingReport, incident_id: 'other-incident' }))
  expect((await screen.findByRole('alert')).textContent).toContain('different incident')

  chooseReport(reportFile({ ...passingReport, status: ['verified'] }))
  expect((await screen.findByRole('alert')).textContent).toContain('valid sandbox verification report')
})

it('keeps the latest report when file reads finish out of order', async () => {
  let resolveFirst
  let resolveSecond
  const first = new File([], 'first.json', { type: 'application/json' })
  const second = new File([], 'second.json', { type: 'application/json' })
  Object.defineProperty(first, 'text', { value: () => new Promise(resolve => { resolveFirst = resolve }) })
  Object.defineProperty(second, 'text', { value: () => new Promise(resolve => { resolveSecond = resolve }) })
  render(<VerificationPanel incidentId="incident-1" supported />)

  chooseReport(first)
  chooseReport(second)
  await act(async () => resolveSecond(JSON.stringify({ ...passingReport, verification_id: 'latest' })))
  await act(async () => resolveFirst(JSON.stringify({ ...passingReport, verification_id: 'stale' })))

  expect(screen.getByText(/Verification latest/)).toBeTruthy()
  expect(screen.queryByText(/Verification stale/)).toBeNull()
})

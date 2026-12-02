// @vitest-environment jsdom
import { act, cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import App from './App'
import { api } from './api'

vi.mock('./api', () => ({
  api: {
    health: vi.fn(),
    logs: vi.fn().mockResolvedValue({ events: [] }),
    events: vi.fn().mockResolvedValue({ events: [] }),
    incidents: vi.fn().mockResolvedValue({ incidents: [] }),
  },
}))

afterEach(() => {
  cleanup()
  vi.clearAllMocks()
  vi.unstubAllGlobals()
})

beforeEach(() => {
  Object.defineProperty(Element.prototype, 'scrollIntoView', {
    configurable: true,
    value: vi.fn(),
  })
})

describe('application shell', () => {
  it('renders navigation and retries after an unavailable backend', async () => {
    let available = false
    api.health.mockImplementation(() => available
      ? Promise.resolve({ status: 'healthy' })
      : Promise.reject(new Error('offline')))

    render(<App />)

    expect(screen.getByRole('button', { name: 'Incidents' }).tabIndex).toBe(0)
    expect(screen.getByRole('button', { name: 'Benchmarks' }).tabIndex).toBe(0)
    const alert = await screen.findByRole('alert')
    expect(alert.textContent).toContain('Unable to confirm API and Elasticsearch availability')

    available = true
    fireEvent.click(screen.getByRole('button', { name: 'Retry connection' }))

    await waitFor(() => expect(screen.queryByRole('alert')).toBeNull())
    expect(screen.getByText('API + Elasticsearch healthy')).not.toBeNull()
  })

  it('opens Incidents and Benchmarks from the keyboard reachable navigation', async () => {
    api.health.mockResolvedValue({ status: 'healthy' })

    render(<App />)
    fireEvent.click(screen.getByRole('button', { name: 'Incidents' }))
    expect(screen.getByRole('heading', { level: 1, name: 'Incidents' })).not.toBeNull()

    fireEvent.click(screen.getByRole('button', { name: 'Benchmarks' }))
    expect(screen.getByRole('heading', { name: 'Benchmarks' })).not.toBeNull()
  })
})

it('keeps evidence scoped when switching from an injection to an Elasticsearch event', async () => {
  const start = '2026-01-01T10:00:00.000Z'
  const end = '2026-01-01T10:01:00.000Z'
  api.health.mockResolvedValue({ status: 'healthy' })
  api.incidents.mockResolvedValue({ count: 2, incidents: [
    { source: 'fault_injection', incident_id: 'a', database: 'first', started_at: start, finished_at: end,
      scenario: 'missing-index' },
    { source: 'fault_injection', incident_id: 'c', database: 'third', started_at: start, finished_at: end },

  ] })
  let finishOld
  api.logs.mockImplementation(async params => {
    if (params.database === 'first') return new Promise(resolve => { finishOld = resolve })
    if (params.database === 'second') return { events: [{ error_message: 'Second database log' }] }
    return { events: [{ event: { id: 'b' }, database: 'second', timestamp: start,
      error_message: 'Elasticsearch log' }] }
  })
  api.events.mockImplementation(async params => {
    if (params.database === 'second' && params.dataset === 'postgresql.database') throw new Error('offline')
    if (params.database === 'second') return { events: Array.from({ length: 100 }, () => ({ '@timestamp': start })) }
    return { events: [] }
  })
  render(<App />)
  expect(screen.getByRole('heading', { level: 1, name: 'Incidents' })).toBeTruthy()
  fireEvent.click(screen.getByRole('button', { name: 'Dashboard' }))
  expect(await screen.findByText('severity not rated')).toBeTruthy()
  fireEvent.click(screen.getByRole('button', { name: /^Incidents/ }))
  fireEvent.click(await screen.findByRole('button', { name: 'View evidence for a' }))
  function expectEvidenceScope(database, since, until) {
    const scope = { database, since, until, limit: 100 }
    expect(api.logs).toHaveBeenCalledWith(scope, expect.anything())
    for (const dataset of ['postgresql.activity', 'postgresql.database']) {
      expect(api.events).toHaveBeenCalledWith({ ...scope, dataset }, expect.anything())
    }
  }
  await waitFor(() => expectEvidenceScope('first', '2026-01-01T09:59:30.000Z', '2026-01-01T10:01:30.000Z'))
  expect(api.incidents).toHaveBeenCalledWith({ since: expect.any(String), limit: 100 }, expect.anything())
  expect(screen.getByText('missing index')).toBeTruthy()
  fireEvent.click(screen.getByRole('button', { name: 'View evidence for c' }))
  await waitFor(() => expectEvidenceScope('third', '2026-01-01T09:59:30.000Z', '2026-01-01T10:01:30.000Z'))
  await act(async () => finishOld({ events: [{ error_message: 'Old database log' }] }))
  expect(screen.queryByText('Old database log')).toBeNull()
  expect(await screen.findByText('No postgresql database metrics in this window.')).toBeTruthy()
  fireEvent.click(screen.getByRole('button', { name: 'Logs' }))
  fireEvent.click(await screen.findByRole('button', { name: 'Browse evidence' }))
  expect(await screen.findByText('PostgreSQL database metrics unavailable.')).toBeTruthy()
  expect(await screen.findByText('Second database log')).toBeTruthy()
  expect(screen.getByText(start, { selector: 'time' })).toBeTruthy()
  expect(screen.getByText('Result limit reached (100).')).toBeTruthy()
  expectEvidenceScope('second', '2026-01-01T09:55:00.000Z', '2026-01-01T10:05:00.000Z')
})

it('submits only the normalized incident from either entry point and ignores late results', async () => {
  const start = '2026-01-01T10:00:00.000Z'
  const finish = '2026-01-01T10:01:00.000Z'
  const injection = {
    incident_id: 'injection', source: 'fault_injection', database: 'postgres',
    window: { start, end: finish },
    evidence: [{ source: 'fault_injection', source_id: 'injection' }],
  }
  const log = {
    incident_id: 'log', source: 'elasticsearch', database: 'postgres',
    window: { start, end: start },
    evidence: [{ source: 'elasticsearch', source_id: 'log' }],
  }
  api.health.mockResolvedValue({ status: 'healthy' })
  api.incidents.mockResolvedValue({ count: 1, incidents: [{
    ...injection, started_at: start, finished_at: finish, normalized_incident: injection,
    scenario: 'hidden', details: { parameters: {}, symptoms: {} },
  }] })
  api.logs.mockResolvedValue({ events: [{
    event: { id: 'log' }, timestamp: start, database: 'postgres', normalized_incident: log,
  }] })
  api.events.mockResolvedValue({ events: [] })

  let finishFirst
  const result = (incidentId, hypothesis) => new Response(JSON.stringify({ type: 'result', result: {
    report: {
      status: 'partial', incident_id: incidentId, root_cause_hypothesis: hypothesis,
      supporting_evidence_ids: [], alternative_explanations: [], missing_evidence: ['Query plan'],
    },
    evidence: {}, trace: [], completion_reason: 'Tool budget reached.',
    raw_model_response: { secret: 'raw response should stay hidden' },
  } }))
  const fetchMock = vi.fn()
    .mockImplementationOnce(() => new Promise(resolve => { finishFirst = resolve }))
    .mockImplementationOnce(async () => result('log', 'Log hypothesis'))
  vi.stubGlobal('fetch', fetchMock)

  render(<App />)
  fireEvent.click(await screen.findByRole('button', { name: 'View evidence for injection' }))
  const investigate = screen.getByRole('button', { name: 'Investigate' })
  fireEvent.click(investigate)
  fireEvent.click(investigate)
  expect(fetchMock).toHaveBeenCalledTimes(1)
  expect(JSON.parse(fetchMock.mock.calls[0][1].body)).toEqual({ incident: injection })

  fireEvent.click(screen.getByRole('button', { name: 'Logs' }))
  fireEvent.click(await screen.findByRole('button', { name: 'Browse evidence' }))
  fireEvent.click(screen.getByRole('button', { name: 'Investigate' }))
  expect(await screen.findByText('Log hypothesis')).toBeTruthy()
  expect(screen.getByText('Query plan')).toBeTruthy()
  expect(fetchMock.mock.calls[1][0]).toBe('/api/v1/investigations/stream')
  expect(JSON.parse(fetchMock.mock.calls[1][1].body)).toEqual({
    incident: { ...log, window: { start: '2026-01-01T09:55:00.000Z', end: '2026-01-01T10:05:00.000Z' } },
  })
  expect(fetchMock.mock.calls[0][1].signal.aborted).toBe(true)
  await act(async () => finishFirst(result('injection', 'Old hypothesis')))
  expect(screen.queryByText('Old hypothesis')).toBeNull()
  expect(screen.queryByText('raw response should stay hidden')).toBeNull()
})

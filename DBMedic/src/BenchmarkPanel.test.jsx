// @vitest-environment jsdom
import { cleanup, fireEvent, render, screen } from '@testing-library/react'
import { afterEach, expect, it } from 'vitest'
import { BenchmarkPanel } from './BenchmarkPanel'

afterEach(cleanup)

function summary(overrides = {}) {
  return {
    planned: 2,
    pending: 0,
    excluded_contaminated: 0,
    scored: 2,
    correct: 1,
    accuracy: 0.5,
    confusion_matrix: {},
    predictions: { diagnosed: 1, ambiguous: 1 },
    timing_samples: 2,
    median_seconds: 1.25,
    p95_seconds: 2.5,
    tool_trace_samples: 2,
    tools: { attempted: 3, successful: 2, unsuccessful: 1 },
    findings: {},
    verification: { verified: 1, rejected: 0, unverified: 1 },
    verification_coverage: 0.5,
    remediation_success_rate: 1,
    ...overrides,
  }
}

function episode(overrides = {}) {
  return {
    episode_id: 'episode-00001',
    incident_id: 'incident-1',
    scenario: 'missing-index',
    mode: 'live',
    prediction: 'diagnosed',
    contaminated: false,
    verification: 'verified',
    artifact: 'episodes/episode-00001.json',
    elapsed_seconds: 1.25,
    tools: { attempted: 2, successful: 2, unsuccessful: 0 },
    findings: [{ rule: 'support_requires_review' }],
    ...overrides,
  }
}

function benchmarkReport() {
  const liveSummary = summary({ planned: 3, pending: 1, scored: 2, correct: 1 })
  const replaySummary = summary({ planned: 1, pending: 0, scored: 1, correct: 1, accuracy: 1 })
  return {
    rubric_version: 2,
    settings: { model: 'test-model', tool_budget: 4, revision: 'abc123' },
    results: {
      live: { overall: liveSummary, scenarios: { 'missing-index': liveSummary, 'lock-contention': liveSummary } },
      replay: { overall: replaySummary, scenarios: { 'missing-index': replaySummary } },
    },
    episodes: [
      episode(),
      episode({ episode_id: 'episode-00002', incident_id: 'incident-2', scenario: 'lock-contention', prediction: 'ambiguous' }),
      episode({ episode_id: 'episode-00003', incident_id: 'incident-3', mode: 'replay' }),
    ],
  }
}

function importFile(report) {
  const file = new File([], 'report.json', { type: 'application/json' })
  Object.defineProperty(file, 'text', { value: () => Promise.resolve(JSON.stringify(report)) })
  fireEvent.change(screen.getByLabelText('Choose benchmark report'), { target: { files: [file] } })
}

it('shows live results and switches to replay results', async () => {
  render(<BenchmarkPanel />)
  importFile(benchmarkReport())

  expect(await screen.findByText('test-model')).toBeTruthy()
  expect(screen.getByText('1 correct of 2 scored')).toBeTruthy()
  expect(screen.getAllByText('lock-contention').length).toBeGreaterThan(0)
  fireEvent.change(screen.getByLabelText('Run mode'), { target: { value: 'replay' } })
  expect(screen.getByText('1 correct of 1 scored')).toBeTruthy()
  expect(screen.getAllByText('episode-00003').length).toBeGreaterThan(0)
  expect(screen.queryByText('episode-00001')).toBeNull()
})

it('filters episodes by scenario and prediction', async () => {
  render(<BenchmarkPanel />)
  importFile(benchmarkReport())
  await screen.findByText('test-model')

  fireEvent.change(screen.getByLabelText('Scenario'), { target: { value: 'lock-contention' } })
  fireEvent.change(screen.getByLabelText('Prediction'), { target: { value: 'ambiguous' } })
  expect(screen.getByText('episode-00002')).toBeTruthy()
  expect(screen.queryByText('episode-00001')).toBeNull()
})

it('reports malformed files and unsupported rubric versions', async () => {
  render(<BenchmarkPanel />)
  importFile({ nope: true })
  expect(await screen.findByRole('alert')).toBeTruthy()

  importFile({ ...benchmarkReport(), rubric_version: 99 })
  expect((await screen.findByRole('alert')).textContent).toContain('does not support')
})

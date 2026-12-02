import { useEffect, useRef, useState } from 'react'

type Counts = Record<string, number>
type Summary = {
  planned: number
  pending: number
  excluded_contaminated: number
  scored: number
  correct: number
  accuracy: number | null
  median_seconds: number | null
  p95_seconds: number | null
  timing_samples: number
  tools: { attempted: number; successful: number; unsuccessful: number }
  verification: Counts
  verification_coverage: number | null
  remediation_success_rate: number | null
}
type Episode = {
  episode_id: string
  incident_id: string
  scenario: string
  mode: 'live' | 'replay'
  prediction: string
  contaminated: boolean
  verification: string
  artifact: string | null
  failure?: string | null
  elapsed_seconds?: number | null
  postgres_snapshot_times?: unknown
  evidence_window?: unknown
  findings?: { rule: string }[]
  tools?: { attempted: number; successful: number; unsuccessful: number } | null
  verification_details?: {
    reason?: string | null
    performance?: Record<string, unknown> | null
    correctness?: Record<string, unknown> | null
  }
}
type BenchmarkReport = {
  rubric_version: number
  settings: { model: string; tool_budget: number; revision: string | null }
  results: Record<'live' | 'replay', {
    overall: Summary
    scenarios: Record<string, Summary>
  }>
  episodes: Episode[]
}

function isRecord(value: unknown): value is Record<string, unknown> {
  return typeof value === 'object' && value !== null && !Array.isArray(value)
}

function isCount(value: unknown): value is number {
  return typeof value === 'number' && Number.isSafeInteger(value) && value >= 0
}

function isRatio(value: unknown): value is number | null {
  return value === null || (typeof value === 'number' && Number.isFinite(value) && value >= 0 && value <= 1)
}

function isCounts(value: unknown): value is Counts {
  return isRecord(value) && Object.values(value).every(isCount)
}

function isSummary(value: unknown): value is Summary {
  if (!isRecord(value) || !isRecord(value.tools)) return false
  return isCount(value.planned)
    && isCount(value.pending)
    && isCount(value.excluded_contaminated)
    && isCount(value.scored)
    && isCount(value.correct)
    && isRatio(value.accuracy)
    && isRatio(value.verification_coverage)
    && isRatio(value.remediation_success_rate)
    && (value.median_seconds === null || (typeof value.median_seconds === 'number' && Number.isFinite(value.median_seconds) && value.median_seconds >= 0))
    && (value.p95_seconds === null || (typeof value.p95_seconds === 'number' && Number.isFinite(value.p95_seconds) && value.p95_seconds >= 0))
    && isCount(value.timing_samples)
    && isCount(value.tools.attempted)
    && isCount(value.tools.successful)
    && isCount(value.tools.unsuccessful)
    && isCounts(value.verification)
}

function parseEpisode(value: unknown): Episode | null {
  if (!isRecord(value)
    || typeof value.episode_id !== 'string'
    || typeof value.incident_id !== 'string'
    || typeof value.scenario !== 'string'
    || !(value.mode === 'live' || value.mode === 'replay')
    || typeof value.prediction !== 'string'
    || typeof value.contaminated !== 'boolean'
    || typeof value.verification !== 'string'
    || !(typeof value.artifact === 'string' || value.artifact === null)) return null

  const optionalNumber = value.elapsed_seconds === undefined || value.elapsed_seconds === null
    || (typeof value.elapsed_seconds === 'number' && Number.isFinite(value.elapsed_seconds) && value.elapsed_seconds >= 0)
  const findingsValid = value.findings === undefined || (Array.isArray(value.findings)
    && value.findings.every(item => isRecord(item) && typeof item.rule === 'string'))
  const toolsValid = value.tools === undefined || value.tools === null || (isRecord(value.tools)
    && isCount(value.tools.attempted) && isCount(value.tools.successful) && isCount(value.tools.unsuccessful))
  const detailsValid = value.verification_details === undefined || value.verification_details === null
    || (isRecord(value.verification_details)
      && (value.verification_details.reason === undefined
        || value.verification_details.reason === null
        || typeof value.verification_details.reason === 'string')
      && (value.verification_details.performance === undefined
        || value.verification_details.performance === null
        || isRecord(value.verification_details.performance))
      && (value.verification_details.correctness === undefined
        || value.verification_details.correctness === null
        || isRecord(value.verification_details.correctness)))
  if (!optionalNumber || !findingsValid || !toolsValid || !detailsValid
    || (value.failure !== undefined && value.failure !== null && typeof value.failure !== 'string')) return null

  return value as unknown as Episode
}

function parseReport(value: unknown): BenchmarkReport {
  if (!isRecord(value) || !Number.isInteger(value.rubric_version)) {
    throw new Error('This file is not a valid DBMedic benchmark report.')
  }
  if (value.rubric_version !== 2) {
    throw new Error(`This report uses rubric version ${value.rubric_version}, which this viewer does not support.`)
  }
  const rawSettings = value.settings
  const rawResults = value.results
  if (!isRecord(rawSettings) || typeof rawSettings.model !== 'string' || !rawSettings.model
    || !isCount(rawSettings.tool_budget) || rawSettings.tool_budget < 1
    || !(rawSettings.revision === undefined || typeof rawSettings.revision === 'string' || rawSettings.revision === null)
    || !isRecord(rawResults) || !isRecord(rawResults.live) || !isRecord(rawResults.replay)
    || !isSummary(rawResults.live.overall) || !isRecord(rawResults.live.scenarios)
    || !Object.values(rawResults.live.scenarios).every(isSummary)
    || !isSummary(rawResults.replay.overall) || !isRecord(rawResults.replay.scenarios)
    || !Object.values(rawResults.replay.scenarios).every(isSummary)
    || !Array.isArray(value.episodes)) {
    throw new Error('The benchmark report is missing required settings or results.')
  }
  const episodes = value.episodes.map(parseEpisode)
  if (episodes.some(episode => episode === null)) {
    throw new Error('The benchmark report contains an invalid episode row.')
  }
  const makeModeResults = (raw: Record<string, unknown>) => ({
    overall: raw.overall as Summary,
    scenarios: Object.fromEntries(Object.entries(raw.scenarios as Record<string, unknown>)
      .map(([name, summary]) => [name, summary as Summary])),
  })
  return {
    rubric_version: 2,
    settings: {
      model: rawSettings.model,
      tool_budget: rawSettings.tool_budget,
      revision: rawSettings.revision ?? null,
    },
    results: {
      live: makeModeResults(rawResults.live),
      replay: makeModeResults(rawResults.replay),
    },
    episodes: episodes as Episode[],
  }
}

function count(value: number) {
  return value.toLocaleString()
}

function duration(value: number | null) {
  return value === null ? 'Not measured' : `${value.toFixed(2)} s`
}

function percentage(value: number | null) {
  return value === null ? 'Not measured' : `${(value * 100).toFixed(1)}%`
}

function verificationSummary(values: Counts) {
  const present = Object.entries(values)
  return present.length ? present.map(([label, total]) => `${label} ${count(total)}`).join(' · ') : 'None'
}

function Metric({ label, value, detail }: { label: string; value: string; detail?: string }) {
  return <article className="benchmark-metric">
    <p>{label}</p><strong>{value}</strong>{detail && <small>{detail}</small>}
  </article>
}

function SummaryView({ summary, scenarios }: { summary: Summary; scenarios: Record<string, Summary> }) {
  return <>
    <div className="benchmark-metrics">
      <Metric label="Accuracy" value={percentage(summary.accuracy)} detail={`${count(summary.correct)} correct of ${count(summary.scored)} scored`} />
      <Metric label="Episodes" value={count(summary.planned)} detail={`${count(summary.pending)} pending · ${count(summary.excluded_contaminated)} excluded`} />
      <Metric label="Median duration" value={duration(summary.median_seconds)} detail={`${count(summary.timing_samples)} timing samples`} />
      <Metric label="95th percentile" value={duration(summary.p95_seconds)} detail={`${count(summary.timing_samples)} timing samples`} />
      <Metric label="Tool calls" value={count(summary.tools.attempted)} detail={`${count(summary.tools.successful)} successful · ${count(summary.tools.unsuccessful)} unsuccessful`} />
      <Metric label="Verification coverage" value={percentage(summary.verification_coverage)} detail={`Remediation success ${percentage(summary.remediation_success_rate)}`} />
    </div>
    <section className="panel benchmark-table-panel">
      <h2>Scenario results</h2>
      <div className="benchmark-table-wrap"><table className="benchmark-table">
        <thead><tr>
          <th scope="col">Scenario</th><th scope="col">Correct / scored</th><th scope="col">Pending</th>
          <th scope="col">Excluded</th><th scope="col">Median / p95</th><th scope="col">Tools</th><th scope="col">Verification</th>
        </tr></thead>
        <tbody>
          <ScenarioRow name="Overall" summary={summary} />
          {Object.entries(scenarios).map(([name, row]) => <ScenarioRow key={name} name={name} summary={row} />)}
        </tbody>
      </table></div>
    </section>
  </>
}

function ScenarioRow({ name, summary }: { name: string; summary: Summary }) {
  return <tr>
    <th scope="row">{name}</th>
    <td>{count(summary.correct)} / {count(summary.scored)} ({percentage(summary.accuracy)})</td>
    <td>{count(summary.pending)}</td><td>{count(summary.excluded_contaminated)}</td>
    <td>{duration(summary.median_seconds)} / {duration(summary.p95_seconds)} <small>({count(summary.timing_samples)} samples)</small></td>
    <td>{count(summary.tools.attempted)}</td><td>{verificationSummary(summary.verification)}</td>
  </tr>
}

function EpisodeList({ episodes }: { episodes: Episode[] }) {
  const [scenario, setScenario] = useState('all')
  const [prediction, setPrediction] = useState('all')
  const scenarios = [...new Set(episodes.map(episode => episode.scenario))].sort()
  const predictions = [...new Set(episodes.map(episode => episode.prediction))].sort()
  const visible = episodes.filter(episode => (scenario === 'all' || episode.scenario === scenario)
    && (prediction === 'all' || episode.prediction === prediction))

  return <section className="panel benchmark-episodes">
    <h2>Episodes</h2>
    <div className="benchmark-filters">
      <label>Scenario
        <select value={scenario} onChange={event => setScenario(event.target.value)}>
          <option value="all">All scenarios</option>
          {scenarios.map(value => <option key={value}>{value}</option>)}
        </select>
      </label>
      <label>Prediction
        <select value={prediction} onChange={event => setPrediction(event.target.value)}>
          <option value="all">All predictions</option>
          {predictions.map(value => <option key={value}>{value}</option>)}
        </select>
      </label>
      <span>{count(visible.length)} of {count(episodes.length)} episodes</span>
    </div>
    {visible.length === 0
      ? <p className="empty-state">No episodes match these filters.</p>
      : <div className="benchmark-episode-list">{visible.map(episode => <details key={`${episode.mode}-${episode.episode_id}`}>
        <summary>
          <strong>{episode.episode_id}</strong> · {episode.scenario} · {episode.prediction}
          {episode.contaminated && <span> · Excluded as contaminated</span>}
        </summary>
        <dl>
          <dt>Incident</dt><dd>{episode.incident_id}</dd>
          <dt>Run mode</dt><dd>{episode.mode}</dd>
          <dt>Verification</dt><dd>{episode.verification}</dd>
          <dt>Duration</dt><dd>{episode.elapsed_seconds == null ? 'Not measured' : duration(episode.elapsed_seconds)}</dd>
          {episode.failure && <><dt>Failure</dt><dd>{episode.failure}</dd></>}
          {episode.evidence_window !== undefined && <><dt>Evidence window</dt><dd><pre>{JSON.stringify(episode.evidence_window, null, 2)}</pre></dd></>}
          {episode.postgres_snapshot_times !== undefined && <><dt>PostgreSQL snapshots</dt><dd><pre>{JSON.stringify(episode.postgres_snapshot_times, null, 2)}</pre></dd></>}
          {episode.findings && episode.findings.length > 0 && <><dt>Findings</dt><dd>{episode.findings.map(item => item.rule).join(', ')}</dd></>}
          {episode.tools && <><dt>Tool calls</dt><dd>{count(episode.tools.attempted)} attempted, {count(episode.tools.successful)} successful, {count(episode.tools.unsuccessful)} unsuccessful</dd></>}
          {episode.verification_details && <><dt>Verification details</dt><dd><pre>{JSON.stringify(episode.verification_details, null, 2)}</pre></dd></>}
          {episode.artifact && <><dt>Episode artifact</dt><dd><code>{episode.artifact}</code></dd></>}
        </dl>
      </details>)}</div>}
  </section>
}

export function BenchmarkPanel() {
  const fileInput = useRef<HTMLInputElement>(null)
  const latestRead = useRef(0)
  const [report, setReport] = useState<BenchmarkReport | null>(null)
  const [reportVersion, setReportVersion] = useState(0)
  const [mode, setMode] = useState<'live' | 'replay'>('live')
  const [error, setError] = useState<string | null>(null)
  const [loading, setLoading] = useState(false)

  useEffect(() => () => { latestRead.current += 1 }, [])

  async function importReport(file?: File) {
    if (!file) return
    const requestId = ++latestRead.current
    setLoading(true)
    setError(null)
    try {
      const parsed = parseReport(JSON.parse(await file.text()))
      if (latestRead.current === requestId) {
        setReport(parsed)
        setReportVersion(requestId)
        setMode('live')
      }
    } catch (cause) {
      if (latestRead.current === requestId) {
        setReport(null)
        setError(cause instanceof Error ? cause.message : 'Could not read this benchmark report.')
      }
    } finally {
      if (latestRead.current === requestId) setLoading(false)
    }
  }

  const selected = report?.results[mode]

  return <section className="benchmark-view" aria-label="Benchmark results">
    <section className="panel benchmark-import">
      <h2>Benchmark report</h2>
      <p>Import a report.json file generated by the DBMedic benchmark command.</p>
      <input ref={fileInput} className="benchmark-file-input" type="file" accept="application/json,.json"
        aria-label="Choose benchmark report" tabIndex={-1} onChange={event => {
          void importReport(event.currentTarget.files?.[0])
          event.currentTarget.value = ''
        }} />
      <button className="browser-btn" type="button" onClick={() => fileInput.current?.click()}>Import benchmark report</button>
      {loading && <p role="status">Reading benchmark report…</p>}
      {error && <p role="alert">{error}</p>}
    </section>
    {report && selected && <>
      <section className="panel benchmark-meta">
        <p>Model <strong>{report.settings.model}</strong></p>
        <p>Tool budget <strong>{report.settings.tool_budget}</strong></p>
        <p>Revision <code>{report.settings.revision ?? 'Not recorded'}</code></p>
        <label>Run mode
          <select value={mode} onChange={event => setMode(event.target.value as 'live' | 'replay')}>
            <option value="live">Live</option><option value="replay">Replay</option>
          </select>
        </label>
      </section>
      <SummaryView summary={selected.overall} scenarios={selected.scenarios} />
      <EpisodeList key={`${reportVersion}-${mode}`} episodes={report.episodes.filter(episode => episode.mode === mode)} />
    </>}
    {!report && !error && !loading && <p className="empty-state">Import a benchmark report to explore its results.</p>}
  </section>
}

# DBMedic

AI-Powered Autonomous PostgreSQL Self-Healing Platform.

## Technology Stack

- Python 3.12
- PostgreSQL 17
- Docker and Docker Compose
- FastAPI
- LangGraph
- OpenAI GPT API
- SQLAlchemy and Psycopg
- ELK Stack
- Pandas and Scikit-learn
- Locust

## Project Architecture

- api: FastAPI backend
- agents: LangGraph autonomous agent
- database: PostgreSQL connectivity
- monitoring: ELK integration
- incident_detection: Incident detection
- sandbox: Isolated PostgreSQL environments
- remediation: Automated database repairs
- verification: Fix validation
- workload: Workload generation
- fault_injection: Incident simulation

## Setup

On Linux or WSL, start PostgreSQL, ELK, FastAPI, and the frontend together
from the repository root:

```bash
bash scripts/start-dev.sh
```

Add `--sandbox` to start the remediation database after setting its passwords
in `.env`, or `--install` to refresh dependencies after switching branches.
Open the UI at http://localhost:3000. Ctrl+C stops the backend and frontend
and leaves the Docker services running. The manual setup below is also available.

Create a virtual environment:

    python -m venv .venv

Activate it and install dependencies:

    pip install -r requirements.txt

Run the API:

    uvicorn src.dbmedic.main:app --host 127.0.0.1 --port 8000

On Windows, run Uvicorn without `--reload`. Its reload process uses an event
loop that cannot start the MCP subprocesses used by investigations.

API documentation:

    http://localhost:8000/docs

The API reads monitoring data from `ELASTICSEARCH_URL` (default `http://localhost:9200`) and indices matching `ELASTICSEARCH_INDEX` (default `dbmedic-postgresql.*-*`). Set `FAULT_INJECTION_RECORD` to override the injector's JSONL record path.

- `GET /api/v1/postgresql/logs?level=error&limit=100` returns normalized PostgreSQL log evidence.
- `GET /api/v1/monitoring/events?dataset=postgresql.activity` returns monitoring events.
- `GET /api/v1/incidents` returns completed fault-injection records from `data/fault_injections/incidents.jsonl`.
- `POST /api/v1/investigations` returns one complete report. `POST /api/v1/investigations/stream` runs the same investigation and sends newline-delimited JSON: `tool_started`, `tool_finished` and `report_started` events, then one `result` or `error`. Blank lines are heartbeats. Closing the connection cancels the run.
- Investigations of fault-injection incidents include the measurements recorded during the run as evidence, without scenario labels.
- The three GET endpoints accept an ISO-8601 `since` timestamp. Limits range from 1 to 500.

### Offline investigations

The investigation API supports three modes through `DBMEDIC_INVESTIGATION_MODE` in
`.env`. Restart FastAPI after changing it.

- `groq` (default) uses the hosted model and reports provider failures. Use this
  mode for live model benchmarks.
- `auto` tries Groq, then Gemini if `GEMINI_API_KEY` is set, then OpenRouter if
  `OPENROUTER_API_KEY` is set. They share `DBMEDIC_DEADLINE_SECONDS`. If a live run breaks (rate limit, provider rejection or
  outage, missing API key, diagnostic tools that cannot start, deadline, or an
  unusable report), it moves to the next provider and finally to an offline replay.
  `scripts/start-dev.sh` uses this mode when none is set.
- `offline` uses local incident records only. It needs no Groq API key or
  diagnostic MCP connection. Set `DBMEDIC_TARGET_DATABASE` in every mode.

Gemini defaults to `gemini-3.8-flash`, which has a free tier in Google AI Studio.
Use a key from a project without billing to stay on it. Google may use free-tier
content to improve its products, and investigations send incident details and
diagnostic results, so use it only with demo data.

OpenRouter defaults to `nvidia/nemotron-3.5-super-vl:free`. Free models there are
limited to 20 requests a minute and 50 a day without purchased credits, and their
hosts may store or train on prompts. Free models change often, so set
`DBMEDIC_OPENROUTER_MODEL` to one that supports tools and structured outputs if
the default is withdrawn.

Invalid settings still return HTTP 503 in every mode. `auto` also needs the live
diagnostic settings.

The replay shows `recorded_*` steps that read measurements saved by the fault
injector. They are not live database calls. The result has `mode: "offline"` and
the completion reason says why the live run failed. Calls that finished before a
failure stay in the trace. Offline replay can diagnose a missing-index demo from
its recorded query plans. Other incidents return an inconclusive result. The
proposed SQL is a candidate for sandbox verification.

## PostgreSQL monitoring

Ensure `.env` defines the PostgreSQL and monitoring values shown in `.env.example`, with unique passwords. Then start the database and monitoring stack from the repository root:

    docker compose --env-file .env -f docker/postgres/docker-compose.yml up -d

Endpoints: Elasticsearch `http://localhost:9200`, Kibana `http://localhost:5601`.

The first PostgreSQL initialization creates a monitoring role from `POSTGRES_MONITOR_USER` and `POSTGRES_MONITOR_PASSWORD`, grants `pg_monitor`, and grants `SELECT` on `pg_stat_activity`, `pg_stat_database`, and `pg_stat_bgwriter`. Existing `postgres_data` volumes skip initialization scripts; apply those grants to the monitoring role manually before starting Elastic Agent.

Import `configs/elk/kibana/postgresql-dashboard.ndjson` in Kibana under **Stack Management → Saved Objects**. The dashboard shows recent PostgreSQL log events and activity metrics; filter `log.level: error` to focus on errors.

This Compose ELK setup disables Elasticsearch authentication for local development. Ports 9200, 5601, and 5044 bind to loopback.

## PostgreSQL fault injection

With the local startup script running, open **Incidents** and click
**Simulate missing-index incident** to run the demo from the browser.
The simulation uses the configured local PostgreSQL connection and refreshes
the incident list when it finishes.

Run faults independently against the PostgreSQL variables in `.env`. If you set the optional `MAIN_DATABASE_URL`, keep its credentials aligned with `POSTGRES_USER`, `POSTGRES_PASSWORD`, `POSTGRES_DB`, and `POSTGRES_PORT`. Every command requires `--confirm-main-db`. Schema-based faults use a temporary `dbmedic_fault_*` schema. The missing-index scenario records the same lookup plan before and after dropping its index, then rolls back the schema. The lock scenario drops its schema after both transactions finish.

    python -m src.dbmedic.fault_injection.injector missing-index --confirm-main-db
    python -m src.dbmedic.fault_injection.injector lock-contention --duration-seconds 3 --confirm-main-db
    python -m src.dbmedic.fault_injection.injector long-transaction --duration-seconds 15 --confirm-main-db
    python -m src.dbmedic.fault_injection.injector connection-saturation --connections 80 --duration-seconds 15 --confirm-main-db

Connection saturation must raise client slot usage to at least 80% and leave the configured number of slots free (five by default). The available slots exclude PostgreSQL's reserved connections. Each run records configuration, target, symptoms, status, UTC times, and duration in `data/fault_injections/incidents.jsonl`. A run cancelled with Ctrl+C is recorded as interrupted.

## PostgreSQL remediation sandbox

Give `SANDBOX_ADMIN_PASSWORD` and `SANDBOX_EXPERIMENT_PASSWORD` distinct local
passwords in `.env`. Set `SANDBOX_DATABASE_URL` to the experiment login on the
sandbox port. Start the sandbox in the same Compose project as your main
PostgreSQL service. Substitute that project name for `postgres` below.

```bash
docker compose --env-file .env -p postgres -f docker/postgres/docker-compose.yml -f docker/postgres/docker-compose.sandbox.yml up -d --wait postgres-sandbox
```

Provision the source dump role once per main cluster. The manager uses
the local socket inside the Compose service for source capture. PostgreSQL
must permit the dump role to authenticate there.

```bash
docker compose --env-file .env -p postgres -f docker/postgres/docker-compose.yml exec -T postgres sh -ec 'psql -X -U "$POSTGRES_USER" -d "$POSTGRES_DB"' < docker/postgres/provision-snapshot.psql
python -m src.dbmedic.sandbox.manager --project postgres capture
python -m src.dbmedic.sandbox.manager --project postgres restore --snapshot SNAPSHOT_ID
python -m src.dbmedic.sandbox.manager --project postgres reset
```

Use the snapshot ID printed by capture. The archive stays under
`data/sandbox/` and contains the source database's committed state. Capture
before the experiment to preserve its starting point. Reset discards the
sandbox working copy and restores that same snapshot. Extensions, foreign
servers, subscriptions and event triggers are outside the supported copy
scope for this local lab.

### Replay a recorded incident

After restoring a snapshot, use the UUID of a completed incident from the
main injector's JSONL log. Set the main database URL to match the endpoint
recorded by the injector. For temporary faults, leave the replay running
while you inspect and remediate the sandbox from another terminal.

```bash
python -m src.dbmedic.sandbox.manager --project postgres replay --incident-id INCIDENT_UUID
```

Use the same project and working directory in the second terminal.

```bash
python -m src.dbmedic.sandbox.manager --project postgres status
python -m src.dbmedic.sandbox.manager --project postgres stop
python -m src.dbmedic.sandbox.manager --project postgres reset
```

Wait for `ready` before testing a temporary fault. Replay accepts
`--duration-seconds` for a longer inspection window, up to 120 seconds.
Stop requests release the worker's sessions. Wait for replay to exit before
resetting. For a missing-index incident, replay prints the schema of a
committed lab table that stays available until reset. Compare its lookup
plan before and after creating the proposed index using the sandbox
experiment login. Connection saturation requires compatible sandbox
capacity and reserves at least one client slot for remediation.

### Investigation benchmark

Export completed fault records from `GET /api/v1/incidents` into individual JSON
files. Create a manifest with paths relative to that file.

```json
{
  "model": "your-configured-model",
  "tool_budget": 8,
  "cases": [{"record": "case.json", "repeats": 2}]
}
```

Use the model and budget configured on the investigation API. The benchmark
records these as experiment metadata. For offline scoring, add
`"replay_result": "saved-investigation-response.json"` to a case. A saved
investigation counts as one episode. Replay has no measured investigation time.

```bash
python -m evaluation.benchmark run --manifest experiment.json --out evaluation/reports/demo
python -m evaluation.benchmark report --run evaluation/reports/demo
```

The runner freezes cases and keeps injector labels in a separate local
`truth.json`. Use the same manifest, output directory, and API URL to resume
missing episodes. The run keeps its original copies of the referenced files.
Use a fresh directory when changing experiment inputs.
Keep the API and benchmark settings consistent across resumed runs. Run against
a disposable experiment environment. Live capture calls the investigation API
using the exported observation window. For transient symptoms, arrange evidence
collection while they are observable or use an archived investigation response.
The reports show live and replay totals separately. The rules flag selected
support and safety indicators for review. A result without flags represents
only what those rules could check.

For a missing-index episode, save its `result.report` as a separate JSON file,
use that exact file as the recommendation for the sandbox verifier, and attach
the resulting verification artifact.

```bash
python -m evaluation.benchmark attach-verification --run evaluation/reports/demo \
  --episode episode-00001 --recommendation recommendation.json --artifact verification.json
python -m evaluation.benchmark report --run evaluation/reports/demo
```

The sandbox verifier's current artifact identifies the incident but lacks a
recommendation digest. The import records the operator's association between
the submitted file and the verifier output, and prevents a verification ID from
being reused across episodes. The report includes the recorded performance and
correctness checks alongside coverage and success counts.

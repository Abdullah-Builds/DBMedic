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

Create a virtual environment:

    python -m venv .venv

Activate it and install dependencies:

    pip install -r requirements.txt

Run the API:

    uvicorn src.dbmedic.main:app --reload

API documentation:

    http://localhost:8000/docs

The API reads monitoring data from `ELASTICSEARCH_URL` (default `http://localhost:9200`) and indices matching `ELASTICSEARCH_INDEX` (default `dbmedic-postgresql.*-*`). Set `FAULT_INJECTION_RECORD` to override the injector's JSONL record path.

- `GET /api/v1/postgresql/logs?level=error&limit=100` returns normalized PostgreSQL log evidence.
- `GET /api/v1/monitoring/events?dataset=postgresql.activity` returns monitoring events.
- `GET /api/v1/incidents` combines Elasticsearch error events with fault-injection records from `data/fault_injections/incidents.jsonl`.
- All three endpoints accept an ISO-8601 `since` timestamp. Limits range from 1 to 500.

## PostgreSQL monitoring

Ensure `.env` defines the PostgreSQL and monitoring values shown in `.env.example`, with unique passwords. Then start the database and monitoring stack from the repository root:

    docker compose --env-file .env -f docker/postgres/docker-compose.yml up -d

Endpoints: Elasticsearch `http://localhost:9200`, Kibana `http://localhost:5601`.

The first PostgreSQL initialization creates a monitoring role from `POSTGRES_MONITOR_USER` and `POSTGRES_MONITOR_PASSWORD`, grants `pg_monitor`, and grants `SELECT` on `pg_stat_activity`, `pg_stat_database`, and `pg_stat_bgwriter`. Existing `postgres_data` volumes skip initialization scripts; apply those grants to the monitoring role manually before starting Elastic Agent.

Import `configs/elk/kibana/postgresql-dashboard.ndjson` in Kibana under **Stack Management → Saved Objects**. The dashboard shows recent PostgreSQL log events and activity metrics; filter `log.level: error` to focus on errors.

This Compose ELK setup disables Elasticsearch authentication for local development. Ports 9200, 5601, and 5044 bind to loopback.

## PostgreSQL fault injection

Run faults independently against `MAIN_DATABASE_URL` or the PostgreSQL variables in `.env`. Every command requires `--confirm-main-db`. Schema-based faults use a temporary `dbmedic_fault_*` schema. The missing-index scenario records the same lookup plan before and after dropping its index, then rolls back the schema. The lock scenario drops its schema after both transactions finish.

    python -m src.dbmedic.fault_injection.injector missing-index --confirm-main-db
    python -m src.dbmedic.fault_injection.injector lock-contention --duration-seconds 3 --confirm-main-db
    python -m src.dbmedic.fault_injection.injector long-transaction --duration-seconds 15 --confirm-main-db
    python -m src.dbmedic.fault_injection.injector connection-saturation --connections 80 --duration-seconds 15 --confirm-main-db

Connection saturation must raise client slot usage to at least 80% and leave the configured number of slots free (five by default). The available slots exclude PostgreSQL's reserved connections. Each run records configuration, target, symptoms, status, UTC times, and duration in `data/fault_injections/incidents.jsonl`. A run cancelled with Ctrl+C is recorded as interrupted.

## Investigate a PostgreSQL incident

The investigation endpoint uses LangGraph to choose diagnostics from two local
MCP servers. The monitoring server reads historical PostgreSQL logs and
metrics through the evidence API. The PostgreSQL server uses a separate role
to inspect live session activity, locks, indexes and estimated query plans.

For a fresh or existing Docker volume, load the Olist tables first. Then
connect as the database administrator and run the provisioning script. It
prompts for a password for the diagnostic login. Pass `-v schema=your_schema`
if you loaded Olist outside `public`.

```bash
psql -h localhost -p 5432 -U dbmedic -d dbmedic -f docker/postgres/provision-diagnostic.psql
```

Set the investigation variables from `.env.example` in your local `.env`.
Use a PostgreSQL DSN for `dbmedic_diagnostic` with the password you set, and
choose an OpenAI model that supports tool calling. Run the API locally so
the monitoring MCP server can reach the evidence URL while an investigation
is in progress.

```bash
python -m uvicorn src.dbmedic.main:app --env-file .env --host 127.0.0.1 --port 8000
```

Submit a normalized incident. Use your actual incident timestamp and
configured database. For an existing incident feed record, the Python
`incident_from_record` adapter supplies the incident envelope. Optional
`workload` and `baseline` objects must match the incident and include provenance.

```bash
curl -fsS http://127.0.0.1:8000/api/v1/investigations \
  -H 'Content-Type: application/json' \
  -d '{
    "incident": {
      "incident_id": "lab-1",
      "source": "operator",
      "database": "dbmedic",
      "window": {"start": "2026-01-01T00:00:00Z"}
    }
  }'
```

An evidence-poor run might return:

```json
{
  "report": {
    "investigation_id": "2ea2cc09-6633-4c0a-98dc-a71f4ac1d6ef",
    "incident_id": "lab-1",
    "status": "inconclusive",
    "root_cause_hypothesis": null,
    "confidence": null,
    "supporting_evidence_ids": [],
    "alternative_explanations": [],
    "missing_evidence": ["No relevant waits were observed during the investigation."],
    "remediation": null
  },
  "evidence": {},
  "trace": [],
  "completion_reason": "The model finished collecting evidence."
}
```

The default budget is 8 diagnostic calls, 6 seconds per call and 60 seconds
overall. Configure them with `DBMEDIC_TOOL_BUDGET`,
`DBMEDIC_TOOL_TIMEOUT_SECONDS` and `DBMEDIC_DEADLINE_SECONDS`. The report
links findings to evidence IDs. The trace shows the tool order, outcomes and
latencies. A diagnosed report includes a remediation recommendation for review.

### Evaluate the investigator

Run the deterministic checks with `python -m pytest -q`. The stdio tests
exercise real MCP subprocesses. To also exercise PostgreSQL diagnostics, set
`DBMEDIC_TEST_DIAGNOSTIC_DSN` for a disposable `dbmedic_test` database with
the diagnostic role and an indexed `olist_orders_dataset` fixture.

For a live model evaluation, submit each scenario during its useful
observation window. Capture lock waits, open transactions and connection usage
while the fault is active. Use a disposable Olist fixture with the tested index
absent for missing-index evaluation, since the injector's private lab table
cannot be inspected from a separate connection. Keep the scenario name and
expected symptoms in the evaluator. Record model, diagnosis accuracy, valid
citations, tool count and elapsed time for each run.

To capture a blind evaluation result from a saved fault-injection entry
in the incidents API response, run:

```bash
python -m evaluation.investigate_incident fault-record.json --model "$DBMEDIC_MODEL"
```

The runner sends the incident envelope and prints the expected scenario
locally alongside the evidence and report for comparison.

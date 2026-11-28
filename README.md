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
<<<<<<< HEAD
=======

The API reads monitoring data from `ELASTICSEARCH_URL` (default `http://localhost:9200`) and indices matching `ELASTICSEARCH_INDEX` (default `dbmedic-postgresql.*-*`). Set `FAULT_INJECTION_RECORD` to override the injector's JSONL record path.

- `GET /api/v1/postgresql/logs?level=error&limit=100` returns normalized PostgreSQL log evidence.
- `GET /api/v1/monitoring/events?dataset=postgresql.activity` returns monitoring events.
- `GET /api/v1/incidents` combines Elasticsearch error events with fault-injection records from `data/fault_injections/incidents.jsonl`.
- All three endpoints accept an ISO-8601 `since` timestamp. Limits range from 1 to 500.

## PostgreSQL monitoring

Ensure `.env` defines the PostgreSQL and monitoring values shown in `.env.example`, with unique passwords. Then start the database and monitoring stack from the repository root:

    docker compose --env-file .env -f docker/postgres/docker-compose.yml up -d

Endpoints: Elasticsearch `http://localhost:9200`, Kibana `http://localhost:5601`.

The first PostgreSQL initialization creates a `pg_monitor` role from `POSTGRES_MONITOR_USER` and `POSTGRES_MONITOR_PASSWORD`. Existing `postgres_data` volumes skip initialization scripts; create that role and grant `pg_monitor` manually before starting Elastic Agent.

Import `configs/elk/kibana/postgresql-dashboard.ndjson` in Kibana under **Stack Management → Saved Objects**. The dashboard shows recent PostgreSQL log events and activity metrics; filter `log.level: error` to focus on errors.

This Compose ELK setup disables Elasticsearch authentication for local development. Ports 9200, 5601, and 5044 bind to loopback.
>>>>>>> 9a678c0 (integrate the elk stack with backend)

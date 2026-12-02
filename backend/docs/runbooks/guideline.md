# DBMedic Run Guide

This guide covers a fresh local setup on Windows using Git Bash, PostgreSQL, the FastAPI backend, and the Olist workload generator. PostgreSQL runs from the repository's Docker Compose file. Elasticsearch can be started separately for API health and event queries. PostgreSQL event ingestion into Elasticsearch requires a running Elastic Agent or another shipper; the current checkout does not include a complete ELK Compose setup or Elastic Agent configuration.

## 1. Prerequisites

- Git and Git Bash
- Python 3.12 or newer
- Docker Desktop with Docker Compose
- Enough memory for PostgreSQL and, if used, Elasticsearch

Check the tools:

```bash
git --version
python --version
docker --version
docker compose version
```

## 2. Get the project

After cloning the repository, change into its root directory. For the current local checkout:

```bash
cd ~/Desktop/agentic/DBMedic
```

Run Python, Docker Compose, and project module commands from this directory. Running Uvicorn from the parent directory causes `ModuleNotFoundError: No module named 'src'`.

## 3. Configure environment

Create the local environment file:

```bash
cp .env.example .env
```

Edit `.env`. The PostgreSQL Compose file requires the following values; add them because they are not currently listed in `.env.example`:

```dotenv
POSTGRES_USER=admin
POSTGRES_PASSWORD=choose-a-local-password
POSTGRES_DB=Olist
POSTGRES_PORT=5433
```

The CSV loader reads `DB_HOST` and `DB_PORT`, while the workload generator can read `POSTGRES_HOST` and `POSTGRES_PORT` when `MAIN_DATABASE_URL` is blank. Add:

```dotenv
DB_HOST=localhost
DB_PORT=5433
DB_SCHEMA=public
POSTGRES_HOST=localhost
MAIN_DATABASE_URL=
ELASTICSEARCH_URL=http://localhost:9200
```

If you prefer `MAIN_DATABASE_URL`, set it to the same PostgreSQL user, password, host, port, and database. URL-encode special characters in the password. The project uses `.env` locally; do not commit it.

## 4. Create the Python environment

```bash
python -m venv .venv
source .venv/Scripts/activate
python -m pip install --upgrade pip
python -m pip install -r requirements.txt
```

The CSV loader currently uses SQLAlchemy's `psycopg2` driver. Install that driver before loading the CSVs:

```bash
python -m pip install psycopg2-binary
```

Activate the virtual environment again whenever you open a new terminal:

```bash
cd ~/Desktop/agentic/DBMedic
source .venv/Scripts/activate
```

## 5. Start PostgreSQL

Start the database container and wait for it to become healthy:

```bash
docker compose --env-file .env -f docker/postgres/docker-compose.yml up -d
docker compose --env-file .env -f docker/postgres/docker-compose.yml ps
```

The database is available on `localhost:${POSTGRES_PORT}`. Confirm readiness, replacing `admin` and `Olist` with the values from `.env` if you changed them:

```bash
docker exec postgres-db pg_isready -U admin -d Olist
```

The Compose file starts PostgreSQL only. Its named volume preserves database contents when the container stops.

## 6. Load the Olist dataset

The CSV files are included under `dataset/`. Load them into the configured database:

```bash
python scripts/schema_generator.py
```

The loader creates lowercase tables in the schema selected by `DB_SCHEMA` (default `public`). It replaces tables with matching names, so rerunning it reloads those Olist tables.

Check that the expected tables exist:

```bash
docker exec postgres-db psql -U admin -d Olist -c '\dt public.olist_*'
```

Expected tables include `olist_orders_dataset`, `olist_order_items_dataset`, `olist_order_payments_dataset`, `olist_customers_dataset`, `olist_products_dataset`, and `olist_sellers_dataset`.

## 7. Start Elasticsearch (optional)

The API defaults to Elasticsearch at `http://localhost:9200`. The repository's current Compose file does not start Elasticsearch. For a local development node, run:

```bash
docker network create dbmedic-elk
docker run -d --name dbmedic-elasticsearch --network dbmedic-elk \
  -p 127.0.0.1:9200:9200 \
  -e discovery.type=single-node \
  -e xpack.security.enabled=false \
  -e ES_JAVA_OPTS='-Xms512m -Xmx512m' \
  docker.elastic.co/elasticsearch/elasticsearch:8.17.2
```

Check that it responds:

```bash
curl http://localhost:9200
```

To open Kibana, start its matching 8.17.2 container on the same Docker network:

```bash
docker run -d --name dbmedic-kibana --network dbmedic-elk \
  -p 127.0.0.1:5601:5601 \
  -e ELASTICSEARCH_HOSTS=http://dbmedic-elasticsearch:9200 \
  docker.elastic.co/kibana/kibana:8.17.2
```

Open `http://localhost:5601`. If Elasticsearch has data, create a Kibana data view for `dbmedic-postgresql.*-*` in **Stack Management → Data Views**.

Elasticsearch being reachable lets `/health` succeed. The monitoring endpoints return events only after PostgreSQL logs or metrics have been shipped into Elasticsearch indices matching `dbmedic-postgresql.*-*`. The current checkout includes a Logstash pipeline file, but does not include a complete Logstash/Elastic Agent startup configuration.

## 8. Run the API

Keep PostgreSQL and Elasticsearch running. In a terminal at the project root with `.venv` active:

```bash
set -a
source .env
set +a
python -m uvicorn src.dbmedic.main:app --reload --host 127.0.0.1 --port 8000
```

Open interactive API documentation:

```text
http://127.0.0.1:8000/docs
```

Check API and Elasticsearch connectivity:

```bash
curl -i http://127.0.0.1:8000/health
```

Available endpoints:

| Endpoint | Purpose |
| --- | --- |
| `GET /` | Basic application status |
| `GET /health` | Checks Elasticsearch connectivity |
| `GET /api/v1/postgresql/logs` | PostgreSQL log events |
| `GET /api/v1/monitoring/events` | PostgreSQL monitoring events |
| `GET /api/v1/incidents` | Elasticsearch error events plus local fault-injection JSONL records |

Examples:

```bash
curl 'http://127.0.0.1:8000/api/v1/postgresql/logs?limit=20'
curl 'http://127.0.0.1:8000/api/v1/postgresql/logs?level=error&limit=20'
curl 'http://127.0.0.1:8000/api/v1/monitoring/events?dataset=postgresql.activity&limit=20'
curl 'http://127.0.0.1:8000/api/v1/incidents?limit=20'
```

Each endpoint accepts an ISO-8601 `since` query parameter. The default lookback is 24 hours; `limit` must be between 1 and 500. A response with `count: 0` means no documents matched the selected index, time range, and filters.

## 9. Run an Olist workload

Run a mixed workload from another terminal. Keep `.venv` active and stay in the project root:

```bash
python -m src.dbmedic.workload.generator \
  --query all \
  --concurrency 4 \
  --rate 10 \
  --duration-seconds 60
```

Options:

- `--query all` randomly mixes all workload types.
- `--concurrency` sets worker count; accepted range is 1-100.
- `--rate` sets target aggregate query starts per second.
- `--duration-seconds` sets the window for starting workload operations. Operations already in progress can finish after that window.
- `--statement-timeout-seconds` sets the PostgreSQL timeout per statement, defaulting to 10 seconds.
- `--output path/to/run.jsonl` selects a new JSONL output file. An existing file is rejected to keep runs separate.

Run one query type independently by choosing `--query` from:

- `customer-order-history`
- `product-analytics`
- `seller-analytics`
- `payment-analytics`
- `order-join`
- `database-read`
- `database-write`

Example:

```bash
python -m src.dbmedic.workload.generator \
  --query seller-analytics \
  --concurrency 2 \
  --rate 3 \
  --duration-seconds 30
```

The command prints query count, actual rate, error count, average latency, p95 latency, and the records file. Per-query UTC timestamps, type, latency, success, and error are saved under `data/workload_runs/` by default. Errors record the exception type and PostgreSQL SQLSTATE when available. The CLI exits with status 1 if no operations succeed. Workload records stay local; the generator does not send per-query measurements to Elasticsearch. The `database-write` workload writes to a temporary table and leaves Olist rows unchanged.

To summarize the newest JSONL run:

```bash
python - <<'PY'
import collections
import glob
import json
import statistics

path = max(glob.glob('data/workload_runs/*.jsonl'))
with open(path, encoding='utf-8') as records_file:
    records = [json.loads(line) for line in records_file if line.strip()]
print('file:', path)
print('queries:', len(records))
print('errors:', sum(not row['success'] for row in records))
print('average latency (ms):', round(statistics.mean(row['latency_ms'] for row in records), 2))
print('query types:', dict(collections.Counter(row['query_type'] for row in records)))
PY
```

## 10. Monitor the workload

The workload JSONL file is the direct source for per-query latency and errors. Elasticsearch monitoring events are separate. If a PostgreSQL metrics shipper is configured, inspect recent activity with:

```bash
curl 'http://127.0.0.1:8000/api/v1/monitoring/events?dataset=postgresql.activity&limit=20'
```

Monitoring sample frequency depends on the Elastic Agent configuration you use. Short queries can finish between activity samples. PostgreSQL slow-query logs also depend on the server's `log_min_duration_statement` setting. Kibana can show these signals only when events are being shipped and indexed.

## 11. Fault injection and agent status

`GET /api/v1/incidents` reads records from `data/fault_injections/incidents.jsonl` when that file exists. In this checkout, `src/dbmedic/fault_injection/injector.py` is currently a placeholder, so the documented fault-injection scenarios are not runnable from this revision. The incident-detection and LangGraph agent files also contain TODO placeholders; a full autonomous investigation/remediation workflow is not available yet.

## 12. Tests

Run the API tests from the project root:

```bash
python -m pytest
```

## 13. Stop services

Stop Uvicorn with `Ctrl+C`. Stop PostgreSQL while retaining its data volume:

```bash
docker compose --env-file .env -f docker/postgres/docker-compose.yml down
```

If you started the optional Elasticsearch container, stop and remove it with:

```bash
docker stop dbmedic-elasticsearch
docker rm dbmedic-elasticsearch
docker stop dbmedic-kibana
docker rm dbmedic-kibana
docker network rm dbmedic-elk
```

## Troubleshooting

- **`ModuleNotFoundError: No module named 'src'`:** change to the `DBMedic` directory before running Python commands.
- **`ModuleNotFoundError: No module named 'psycopg2'`:** install the CSV loader's driver with `python -m pip install psycopg2-binary`.
- **PostgreSQL connection refused:** check `docker compose ... ps`, `POSTGRES_PORT`, `DB_PORT`, and the database URL.
- **API `/health` returns 503:** start Elasticsearch and ensure `ELASTICSEARCH_URL` points to it.
- **API returns zero events:** confirm documents exist in `dbmedic-postgresql.*-*`, check the event's timestamp against the default 24-hour window, and remove filters such as `level=error` when inspecting all logs.
- **Workload cannot find Olist tables:** load the CSV files, confirm `DB_SCHEMA`, and ensure the workload's database settings point to the same database used by the loader.

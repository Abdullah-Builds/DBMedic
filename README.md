# DBMedic

<p align="center">
  <img src="backend/DBMedic/src/assets/hero.png" alt="DBMedic layered database artwork" width="150">
</p>

<p align="center">
  A local platform for investigating PostgreSQL incidents and validating proposed fixes in an isolated sandbox.
</p>

<p align="center">
  <img alt="Python 3.12" src="https://img.shields.io/badge/Python-3.12-3776AB?logo=python&logoColor=white">
  <img alt="FastAPI" src="https://img.shields.io/badge/API-FastAPI-009688?logo=fastapi&logoColor=white">
  <img alt="React 19" src="https://img.shields.io/badge/UI-React_19-61DAFB?logo=react&logoColor=black">
  <img alt="TypeScript" src="https://img.shields.io/badge/TypeScript-7-3178C6?logo=typescript&logoColor=white">
  <img alt="PostgreSQL 16" src="https://img.shields.io/badge/PostgreSQL-16-4169E1?logo=postgresql&logoColor=white">
  <img alt="Docker Compose" src="https://img.shields.io/badge/containers-Docker_Compose-2496ED?logo=docker&logoColor=white">
  <a href="https://github.com/Abdullah-Builds/DBMedic">
    <img alt="GitHub stars" src="https://img.shields.io/github/stars/Abdullah-Builds/DBMedic?style=social">
  </a>
</p>

DBMedic brings PostgreSQL monitoring, incident evidence, AI-assisted diagnosis, sandbox verification, and benchmark reporting into one development project. The React interface talks to a FastAPI service; the service gathers evidence from Elasticsearch and can run bounded investigations with LangGraph.

The agent is designed to inspect the main database with read-only diagnostic access. Proposed changes are tested against an isolated PostgreSQL sandbox. The separate deployment controller supports operator-approved deployment of verified changes.

## Contents

- [Features](#features)
- [Architecture](#architecture)
- [Technology](#technology)
- [Repository layout](#repository-layout)
- [Requirements](#requirements)
- [Quick start](#quick-start)
- [Frontend development](#frontend-development)
- [Backend and API](#backend-and-api)
- [Configuration](#configuration)
- [Monitoring stack](#monitoring-stack)
- [Incident simulation](#incident-simulation)
- [Sandbox verification](#sandbox-verification)
- [Benchmarking](#benchmarking)
- [Build and checks](#build-and-checks)
- [Deployment notes](#deployment-notes)
- [Project documentation](#project-documentation)

## Features

- **PostgreSQL monitoring:** collect database logs and activity through Elastic Agent, Logstash, and Elasticsearch; explore dashboards in Kibana.
- **Incident evidence:** browse recent incidents, PostgreSQL logs, and monitoring events in the web interface.
- **AI-assisted investigation:** run an investigation from an incident record, inspect its evidence and tool trace, and review the suggested diagnosis.
- **Provider modes:** use Groq directly, try configured providers in sequence with **auto**, or run offline replay using recorded incident measurements.
- **Isolated remediation workflow:** capture and replay database state in a sandbox, test a candidate fix, and inspect verification results.
- **Deployment controls:** prepare, approve, apply, monitor, and roll back verified changes through the operator-facing deployment controller.
- **Evaluation tools:** compare live investigations with replay results and inspect reports by scenario and episode.
- **Local incident simulation:** run a controlled missing-index demo from the UI when the local development launcher enables simulation.

## Architecture

The web app, API, monitoring services, investigation tools, sandbox, and deployment controller have separate responsibilities. The investigation agent proposes a fix; the sandbox verifier and operator-controlled deployment path handle changes.

```mermaid
flowchart LR
    UI[React web UI] <--> API[FastAPI]
    PG[(Main PostgreSQL)] --> EA[Elastic Agent]
    EA --> LS[Logstash]
    LS --> ES[(Elasticsearch)]
    ES --> KB[Kibana]
    API --> ES
    API --> AG[LangGraph investigation]
    AG --> MCP[MCP diagnostic tools]
    MCP --> ES
    MCP --> RO[Read-only PostgreSQL access]
    AG --> FIX[Candidate remediation]
    FIX --> SB[(Isolated PostgreSQL sandbox)]
    SB --> VER[Verification artifact]
    VER --> OC[Operator-approved deployment controller]
    OC --> PG
    VER --> EVAL[Benchmark and evaluation]
```

> The deployment controller is an operator workflow, not an automatic action taken by the web investigation endpoint.

## Technology

| Area | Main technologies |
| --- | --- |
| Frontend | React 19, TypeScript, Vite, CSS |
| Backend API | Python 3.12, FastAPI, Uvicorn, Pydantic |
| Investigation | LangGraph, LangChain, MCP |
| Model providers | Groq, Gemini, OpenRouter (configurable) |
| Database | PostgreSQL 16 in the supplied Compose configuration, SQLAlchemy, Psycopg |
| Monitoring | Elastic Agent, Logstash, Elasticsearch, Kibana |
| Sandbox and deployment | Docker Compose, PostgreSQL, verification and operator controller modules |
| Evaluation | Pandas, scikit-learn |

## Repository layout

```text
.
├── README.md
└── backend/
    ├── DBMedic/             # Tracked React + TypeScript frontend
    ├── src/dbmedic/         # FastAPI API and investigation/remediation modules
    ├── tests/               # Backend unit and integration tests
    ├── docker/postgres/     # PostgreSQL, monitoring, and sandbox Compose files
    ├── configs/elk/         # Elastic Agent, Logstash, and Kibana configuration
    ├── evaluation/          # Investigation benchmark and reporting tools
    ├── dataset/             # Olist sample data
    ├── docs/                # Architecture, runbooks, and deployment guidance
    ├── scripts/start-dev.sh # Linux/WSL integrated development launcher
    ├── requirements.txt
    └── .env.example
```

Generated incident records, sandbox snapshots, and evaluation runs are stored under backend/data/ or the selected evaluation output directory.

## Requirements

- Python 3.12
- Node.js 24 LTS and npm
- Docker Engine or Docker Desktop with the Compose plugin
- Bash for the integrated launcher (bash is available in WSL)
- A model API key only when using a hosted investigation provider

The Compose services bind their published ports to loopback for local development. The supplied monitoring Compose file uses PostgreSQL 16 and Elastic Stack 8.17.2.

## Quick start

The integrated launcher is intended for Linux and WSL. It starts PostgreSQL and the monitoring services, then runs the API and frontend.

```bash
cd backend
cp .env.example .env
```

Edit backend/.env before starting:

1. Replace the sample PostgreSQL and monitoring passwords with unique local values.
2. For a no-provider local demo, set DBMEDIC_INVESTIGATION_MODE=offline.
3. For live investigations, set a provider mode and complete the related values described in [Configuration](#configuration).

Then run:

```bash
bash scripts/start-dev.sh
```

On the first run, the launcher creates the Python environment and installs frontend dependencies as needed. Open:

| Service | Local URL | What it provides |
| --- | --- | --- |
| DBMedic UI | <http://localhost:3000> | Incidents, logs, events, investigation, verification, and benchmarks |
| API docs | <http://127.0.0.1:8000/docs> | Interactive FastAPI documentation |
| API health | <http://127.0.0.1:8000/health> | API and Elasticsearch connectivity |
| Kibana | <http://127.0.0.1:5601> | PostgreSQL monitoring dashboard |
| Elasticsearch | <http://127.0.0.1:9200> | Local monitoring data service |

Press **Ctrl+C** to stop the API and frontend. The launcher leaves Docker services running. Stop those separately with the matching Compose project and file:

```bash
docker compose --env-file .env -f docker/postgres/docker-compose.yml down
```

### Windows PowerShell setup

Run the backend and frontend in separate terminals. From the repository root, prepare Python:

```powershell
Set-Location backend
Copy-Item .env.example .env
py -3.12 -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install -r requirements.txt
```

Edit backend/.env, start Docker services, then launch the API without --reload:

```powershell
docker compose --env-file .env -f docker/postgres/docker-compose.yml up -d
python -m uvicorn src.dbmedic.main:app --host 127.0.0.1 --port 8000
```

In a second terminal:

```powershell
Set-Location backend\DBMedic
npm ci
npm run dev
```

The Vite development server is configured for port 3000 and proxies /api/v1 and /health to the API on port 8000.

## Frontend development

The tracked frontend is in backend/DBMedic. It is a React and TypeScript single-page app built with Vite.

```bash
cd backend/DBMedic
npm ci
npm run dev
```

The main views cover the dashboard, Elasticsearch status, PostgreSQL logs, monitoring events, incidents, and benchmarks. From an incident, users can open its evidence, run an investigation, and inspect sandbox verification output.

Build a production bundle with:

```bash
npm run build
```

Vite writes the static site to backend/DBMedic/dist/. For a deployed build, serve that directory and forward /api/v1 and /health to FastAPI on the same origin.

## Backend and API

The FastAPI app is backend/src/dbmedic/main.py. Run commands from backend/ so Python can import the src.dbmedic package:

```bash
cd backend
python -m venv .venv
source .venv/bin/activate
python -m pip install -r requirements.txt
python -m uvicorn src.dbmedic.main:app --host 127.0.0.1 --port 8000
```

On Windows, use .\.venv\Scripts\python.exe in place of python after creating the environment. Do not use Uvicorn --reload on Windows; the investigation workflow launches MCP subprocesses.

| Method | Route | Purpose |
| --- | --- | --- |
| GET | / | API identity and process status |
| GET | /health | Checks API-to-Elasticsearch connectivity |
| GET | /api/v1/postgresql/logs | Query PostgreSQL log evidence |
| GET | /api/v1/monitoring/events | Query monitoring events |
| GET | /api/v1/incidents | List recorded incidents |
| POST | /api/v1/incidents/simulate | Run a local demo simulation when enabled |
| POST | /api/v1/investigations | Run one investigation and return its report |
| POST | /api/v1/investigations/stream | Stream investigation progress as newline-delimited JSON |

The evidence endpoints accept time filters and limits; the API docs show request schemas and supported query parameters. The health endpoint verifies Elasticsearch availability. It does not check PostgreSQL or Kibana.

## Configuration

Copy backend/.env.example to backend/.env. Keep secrets local and do not commit the populated file.

| Variable | Purpose |
| --- | --- |
| POSTGRES_USER, POSTGRES_PASSWORD, POSTGRES_DB, POSTGRES_PORT | Main local PostgreSQL service |
| POSTGRES_MONITOR_USER, POSTGRES_MONITOR_PASSWORD | Read-only monitoring account created on first database initialization |
| ELASTICSEARCH_URL | Elasticsearch URL; defaults to http://localhost:9200 |
| ELASTICSEARCH_INDEX | Optional index pattern override; default is dbmedic-postgresql.*-* |
| DBMEDIC_INVESTIGATION_MODE | groq, auto, or offline |
| DBMEDIC_TARGET_DATABASE | Database the investigation is scoped to |
| DBMEDIC_DIAGNOSTIC_DSN | Read-only diagnostic connection used by live investigations |
| DBMEDIC_EVIDENCE_URL | API origin used by the investigation tools |
| DBMEDIC_MODEL | Model name for the Groq-compatible provider |
| GROQ_API_KEY | Key for Groq |
| GEMINI_API_KEY, DBMEDIC_GEMINI_MODEL | Optional Gemini provider for auto mode |
| OPENROUTER_API_KEY, DBMEDIC_OPENROUTER_MODEL | Optional OpenRouter provider for auto mode |
| DBMEDIC_TOOL_BUDGET | Maximum investigation tool calls (1–12) |
| SANDBOX_ADMIN_PASSWORD, SANDBOX_EXPERIMENT_PASSWORD, SANDBOX_DATABASE_URL | Isolated PostgreSQL sandbox credentials and URL |

Investigation modes:

- **groq** uses the configured Groq API and reports provider failures.
- **auto** tries configured live providers in order (Groq, Gemini, OpenRouter), then uses offline replay if the live run fails. Configure the target, model, evidence URL, diagnostic DSN, and any provider keys you intend to use.
- **offline** uses recorded incident measurements and does not require model credentials or a diagnostic MCP connection. It still requires DBMEDIC_TARGET_DATABASE.

For live investigations, use a read-only diagnostic PostgreSQL role and a local/demo dataset. The investigation request can contain incident details and diagnostic results sent to the selected model provider.

## Monitoring stack

The integrated launcher starts the monitoring stack. To manage it directly, run from backend/ after configuring .env:

```bash
docker compose --env-file .env -f docker/postgres/docker-compose.yml up -d
```

Services include PostgreSQL, Elastic Agent, Logstash, Elasticsearch, and Kibana. On first initialization, the PostgreSQL entrypoint creates a monitoring role and grants it the required monitoring views. If you already have a postgres_data volume, initialization scripts will not run again; apply the monitoring grants manually before starting Elastic Agent.

Import backend/configs/elk/kibana/postgresql-dashboard.ndjson in Kibana under **Stack Management → Saved Objects**. The local Compose configuration disables Elasticsearch authentication, so keep it bound to loopback and do not expose it to an untrusted network.

## Incident simulation

The integrated development launcher enables the browser's local missing-index simulation. It runs against the configured local PostgreSQL database and writes completed records to backend/data/fault_injections/incidents.jsonl.

For standalone fault injection, run commands from backend/. Each command requires --confirm-main-db; use a disposable local database:

```bash
python -m src.dbmedic.fault_injection.injector missing-index --confirm-main-db
python -m src.dbmedic.fault_injection.injector lock-contention --duration-seconds 3 --confirm-main-db
python -m src.dbmedic.fault_injection.injector long-transaction --duration-seconds 15 --confirm-main-db
python -m src.dbmedic.fault_injection.injector connection-saturation --connections 80 --duration-seconds 15 --confirm-main-db
```

The injector records scenario, target, symptoms, status, and timestamps in the incident JSONL file. Temporary schema-based scenarios clean up their test schema when they finish.

## Sandbox verification

The optional sandbox runs as a separate PostgreSQL service. Set distinct sandbox admin and experiment passwords in .env, then start it in the same Compose project as the main database:

```bash
cd backend
docker compose --env-file .env -p postgres \
  -f docker/postgres/docker-compose.yml \
  -f docker/postgres/docker-compose.sandbox.yml \
  up -d --wait postgres-sandbox
```

The sandbox manager can capture a snapshot, restore it, replay an incident, and reset the working copy. Use a disposable local database and follow the detailed sequence in [backend/README.md](backend/README.md#postgresql-remediation-sandbox). Verification reports are stored under backend/data/sandbox/ and can be imported into the UI for review.

## Benchmarking

The benchmark runner is in backend/evaluation/benchmark.py. From backend/, provide a manifest that points to incident records and choose an output directory:

```bash
python -m evaluation.benchmark run --manifest experiment.json --out evaluation/reports/demo
python -m evaluation.benchmark report --run evaluation/reports/demo
```

The UI's **Benchmarks** view can import the generated report.json, compare live and replay results, and inspect individual episodes. See [backend/README.md](backend/README.md#investigation-benchmark) for manifest format, resume behavior, and verification-artifact imports.

## Build and checks

Run frontend checks from backend/DBMedic/:

```bash
npm run lint
npm run typecheck
npm test -- --run
npm run build
```

Run backend tests from backend/:

```bash
python -m pytest
```

## Deployment notes

- The backend Dockerfile builds the API image. Build it from backend/ with docker build -t dbmedic-api ..
- Build the frontend with npm run build in backend/DBMedic/, then serve dist/ behind a web server or reverse proxy.
- Forward /api/v1 and /health from the frontend origin to FastAPI.
- Keep monitoring and database ports private. The development Compose file disables Elasticsearch authentication and is intended for local use.
- The investigation agent should use read-only access to the main database. Route any change through sandbox verification and the operator approval workflow.

## Project documentation

- [Backend setup and operational guide](backend/README.md)
- [Frontend guide](backend/DBMedic/README.md)
- [Architecture overview](backend/docs/architecture/ARCHITECTURE.md)
- [Technology stack notes](backend/docs/architecture/TECH_STACK.md)
- [Deployment operator guide](backend/docs/deployment/operator.md)
- [Sandbox runbook](backend/docs/runbooks/guideline.md)


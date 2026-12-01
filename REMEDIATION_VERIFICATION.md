# Sandbox remediation verification

End-to-end local guide for DBMedic's sandbox remediation verifier. Current verifier supports the synthetic `missing-index` incident only.

## Requirements

- Windows PowerShell 7, Docker Desktop with Compose, Python 3.12, and Git.
- A PostgreSQL database reachable through the main Compose service. For the agent investigation tools, the database should also contain the Olist `olist_orders_dataset` table.
- A Groq API key and supported model name if generating the recommendation through the AI endpoint.
- Run commands from `backend/` unless a step says otherwise.

## Configure Python and environment

```powershell
Set-Location C:\Users\Lenovo\Desktop\agentic\backend

python -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install -r requirements.txt

if (-not (Test-Path .env)) { Copy-Item .env.example .env }
notepad .env
```

Set distinct local values for `POSTGRES_PASSWORD`, `POSTGRES_MONITOR_PASSWORD`, `SANDBOX_ADMIN_PASSWORD`, and `SANDBOX_EXPERIMENT_PASSWORD`. Ensure `MAIN_DATABASE_URL` matches the main PostgreSQL credentials and `SANDBOX_DATABASE_URL` matches the sandbox experiment role and port, usually `5433`. Use `POSTGRES_USER` and `POSTGRES_DB` from `.env` in database commands; this workspace currently has `admin` and `Olist`.

## Start PostgreSQL and the sandbox

Start the main Compose stack and sandbox service:

```powershell
docker compose --env-file .env -p postgres -f docker/postgres/docker-compose.yml up -d --wait

docker compose --env-file .env -p postgres -f docker/postgres/docker-compose.yml -f docker/postgres/docker-compose.sandbox.yml up -d --wait postgres-sandbox
```

Provision the main database's snapshot role once per main database cluster:

```powershell
Get-Content -Raw docker/postgres/provision-snapshot.psql |
    docker compose --env-file .env -p postgres -f docker/postgres/docker-compose.yml exec -T postgres sh -ec 'psql -X -U "$POSTGRES_USER" -d "$POSTGRES_DB"'
```

Provision the read-only agent diagnostic role if the AI investigation endpoint is not already configured. Script skips its interactive password prompt; set the role password afterward:

```powershell
Get-Content -Raw docker/postgres/provision-diagnostic.psql |
    docker compose --env-file .env -p postgres -f docker/postgres/docker-compose.yml exec -T postgres sh -ec 'psql -X -U "$POSTGRES_USER" -d "$POSTGRES_DB" -v ON_ERROR_STOP=1 -v skip_password=1'

docker compose --env-file .env -p postgres -f docker/postgres/docker-compose.yml exec -it postgres sh -ec 'psql -X -U "$POSTGRES_USER" -d "$POSTGRES_DB"'
```

At the `psql` prompt, set a distinct password, then exit:

```sql
ALTER ROLE dbmedic_diagnostic PASSWORD 'YOUR_DIAGNOSTIC_PASSWORD';
\q
```

Set the diagnostic role password to a unique local password. Use the same value in the diagnostic DSN. If the main database is not `Olist`, replace that database name with `POSTGRES_DB` from `.env`.

For an existing sandbox data volume created before cluster identity setup, bootstrap the trusted identity once:

```powershell
docker compose --env-file .env -p postgres -f docker/postgres/docker-compose.yml -f docker/postgres/docker-compose.sandbox.yml exec -T postgres-sandbox psql -X -U dbmedic_sandbox_admin -d postgres -v ON_ERROR_STOP=1 -c "CREATE SCHEMA IF NOT EXISTS dbmedic_control; REVOKE ALL ON SCHEMA dbmedic_control FROM PUBLIC; CREATE TABLE IF NOT EXISTS dbmedic_control.identity (cluster_id text NOT NULL); INSERT INTO dbmedic_control.identity SELECT system_identifier::text FROM pg_control_system() WHERE NOT EXISTS (SELECT 1 FROM dbmedic_control.identity);"
```

## Capture a baseline and create a source incident

Capture the main database before fault injection:

```powershell
$snapshot = python -m src.dbmedic.sandbox.manager --project postgres capture | ConvertFrom-Json
$snapshotId = $snapshot.snapshot_id
$snapshotId
```

Create the completed missing-index incident on the main database:

```powershell
python -m src.dbmedic.fault_injection.injector missing-index --confirm-main-db

$incident = Get-Content data/fault_injections/incidents.jsonl |
    ForEach-Object { $_ | ConvertFrom-Json } |
    Where-Object { $_.scenario -eq 'missing-index' -and $_.status -eq 'completed' } |
    Select-Object -Last 1
$incidentId = $incident.incident_id
$incidentId
```

The injector rolls its temporary schema back on the main database. The recorded incident parameters let the sandbox replay create a committed lab fixture.

## Generate the AI recommendation

Set these values in `.env`. Use the database name from `POSTGRES_DB`, the diagnostic role password set above, and an available model name:

```env
DBMEDIC_TARGET_DATABASE=Olist
DBMEDIC_SCHEMA_NAME=public
DBMEDIC_DIAGNOSTIC_DSN=postgresql://dbmedic_diagnostic:YOUR_DIAGNOSTIC_PASSWORD@127.0.0.1:5433/Olist
DBMEDIC_EVIDENCE_URL=http://127.0.0.1:8000
DBMEDIC_MODEL=YOUR_GROQ_MODEL
DBMEDIC_TOOL_BUDGET=1
GROQ_API_KEY=YOUR_GROQ_API_KEY
```

The API loads `backend/.env` when its investigation route imports. Start Uvicorn:

```powershell
uvicorn src.dbmedic.main:app --reload
```

In the original PowerShell terminal, build an investigation request from the recorded incident and save the complete AI response. AI `remediation.sql` must use `{{incident_table}}` exactly once and target its `lookup_key` column.

```powershell
$source = @{ source = 'fault_injection'; source_id = $incidentId }
$body = @{
    incident = @{
        incident_id = $incidentId
        source = 'fault_injection'
        database = $incident.target.database
        window = @{ start = $incident.started_at; end = $incident.finished_at }
        symptoms = @(@{
            description = 'Recorded missing-index lookup used a sequential scan'
            provenance = $source
        })
        evidence = @($source)
    }
} | ConvertTo-Json -Depth 10

$response = Invoke-RestMethod -Method Post -Uri 'http://127.0.0.1:8000/api/v1/investigations' -ContentType 'application/json' -Body $body
[System.IO.File]::WriteAllText((Join-Path $PWD 'investigation.json'), ($response | ConvertTo-Json -Depth 30), [System.Text.UTF8Encoding]::new($false))

$recommendation = Get-Content investigation.json -Raw | ConvertFrom-Json
$recommendation.report.remediation.sql
```

Continue only when the report is `diagnosed` and its SQL contains `{{incident_table}}` exactly once. If you already have the full investigation JSON response, save it as `investigation.json` and skip this section.

## Restore, replay, and verify

Restore the captured baseline. Replay the source incident against the sandbox:

```powershell
python -m src.dbmedic.sandbox.manager --project postgres restore --snapshot $snapshotId
python -m src.dbmedic.sandbox.manager --project postgres replay --incident-id $incidentId
```

Approve and run the candidate in the sandbox only:

```powershell
python -m src.dbmedic.sandbox.manager --project postgres verify --incident-id $incidentId --recommendation investigation.json --approved
```

`--approved` is required. The investigation agent uses at most one diagnostic tool call by default (`DBMEDIC_TOOL_BUDGET`). Verification checks the original sequential-scan symptom, executes the recorded lookup five times before and after the fix, compares median execution time and query plan, and checks table data and returned rows. SQL commits only when every check passes. A rejected candidate rolls back and exits nonzero.

Inspect the newest structured report:

```powershell
$reportFile = Get-ChildItem data/sandbox/postgres/verification/*.json |
    Sort-Object LastWriteTime -Descending |
    Select-Object -First 1
$report = Get-Content $reportFile.FullName -Raw | ConvertFrom-Json
$report | Format-List status, success, reason, performance, correctness, sql_committed, sql_rolled_back
```

Success means `status` is `verified`, `success` is `True`, and `sql_committed` is `True`. Rejection means `status` is `rejected`; inspect `reason` and `performance`/`correctness` details.

## Reset or stop

Reset restores the captured snapshot, removing the replay fixture and any verified index from the sandbox:

```powershell
python -m src.dbmedic.sandbox.manager --project postgres reset
```

Stop the Compose stack when finished:

```powershell
docker compose --env-file .env -p postgres -f docker/postgres/docker-compose.yml -f docker/postgres/docker-compose.sandbox.yml down
```

This guide does not use `down -v`; named database volumes remain intact.

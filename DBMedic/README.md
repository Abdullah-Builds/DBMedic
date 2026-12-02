# DBMedic frontend

## Local development

Use Node.js 24 LTS and npm for the frontend. Start the API in one terminal
from the repository root:

```sh
python -m venv .venv
source .venv/bin/activate
python -m pip install -r requirements.txt
uvicorn src.dbmedic.main:app --host 127.0.0.1 --port 8000
```

On Windows PowerShell, run the API from the repository root with:

```powershell
.\.venv\Scripts\python.exe -m uvicorn src.dbmedic.main:app --host 127.0.0.1 --port 8000
```

Leave out `--reload` so Uvicorn can start the MCP subprocesses required by investigations.

In a second terminal, start from the repository root:

```sh
cd DBMedic
npm ci
npm run dev
```

Open http://localhost:3000. Vite proxies `/api/v1` and `/health` to
`http://127.0.0.1:8000`. The shell renders if the API is down and offers a
retry. A healthy `/health` response confirms API and Elasticsearch availability;
it does not check PostgreSQL or Kibana.

Start the monitoring stack as described in the [main README](../README.md#postgresql-monitoring)
to populate the dashboard. For a deployed build, serve `dist/` and forward
`/api/v1` and `/health` to FastAPI on the same origin.

The Incidents page lists incidents from the past 24 hours. Select **View evidence**
to browse logs and monitoring events from the same database. Completed injections
use their recorded start and finish. For an Elasticsearch event, open **Logs** and select **Browse evidence** on a
row with a database and timestamp. The browser includes five minutes on either
side, in UTC.

For a missing-index fault-injection incident, the **Sandbox verification** panel
accepts the JSON report produced by the verifier. Select the report from
`data/sandbox/<project>/verification/` to view its outcome, before-and-after query
measurements, performance and correctness checks, and transaction result. The
report must belong to the selected incident.

## Checks

```sh
npm run typecheck
npm test -- --run
npm run build
```

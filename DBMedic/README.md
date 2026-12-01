# DBMedic frontend

## Local development

Start the API in one terminal from `backend`:

```sh
python -m venv .venv
# Activate the environment, then:
pip install -r requirements.txt
uvicorn src.dbmedic.main:app --reload --host 127.0.0.1 --port 8000
```

In a second terminal, from `frontend/DBMedic`:

```sh
npm ci
npm run dev
```

Open http://localhost:3000. Vite proxies `/api/v1` and `/health` to
`http://127.0.0.1:8000`. The shell renders if the API is down and offers a
retry. A healthy `/health` response confirms API and Elasticsearch availability;
it does not check PostgreSQL or Kibana.

## Checks

```sh
npm run typecheck
npm test -- --run
npm run build
```

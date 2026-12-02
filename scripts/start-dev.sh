#!/usr/bin/env bash
set -euo pipefail

usage() {
  cat <<'EOF'
Usage: bash scripts/start-dev.sh [--sandbox] [--install]

Start PostgreSQL and ELK, then run FastAPI and Vite in this terminal.
  --sandbox  Also start the remediation sandbox.
  --install  Refresh Python and frontend dependencies.

Set COMPOSE_PROJECT_NAME to override the detected Docker Compose project.
Ctrl+C stops FastAPI and Vite. Docker services stay running.
EOF
}

sandbox=false
install=false
while (( $# )); do
  case "$1" in
    --sandbox) sandbox=true ;;
    --install) install=true ;;
    -h|--help) usage; exit 0 ;;
    *) usage >&2; exit 2 ;;
  esac
  shift
done

root="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$root"

die() {
  printf '%s\n' "$*" >&2
  exit 1
}

for tool in docker curl node npm; do
  command -v "$tool" >/dev/null || die "Install $tool before starting DBMedic."
done

if [[ ! -f .env ]]; then
  cp .env.example .env
  die "Created .env. Configure your local database credentials there, then run this command again."
fi

for port in 8000 3000; do
  if curl -s --max-time 1 "http://127.0.0.1:$port/" >/dev/null 2>&1; then
    die "An HTTP server is already listening on port $port. Stop it before starting DBMedic."
  fi
done

docker info >/dev/null || die "Start Docker and make sure your account can access it."
docker compose version >/dev/null

project="${COMPOSE_PROJECT_NAME:-}"
for container in postgres-db dbmedic-elasticsearch dbmedic-kibana dbmedic-logstash dbmedic-elastic-agent; do
  if owner="$(docker inspect --format '{{index .Config.Labels "com.docker.compose.project"}}' "$container" 2>/dev/null)"; then
    [[ -n "$owner" ]] || die "Container $container exists without a Compose project label."
    [[ -z "$project" || "$project" == "$owner" ]] ||
      die "Container $container belongs to Compose project $owner, but the selected project is $project."
    project="$owner"
  fi
done

compose=(docker compose -p "${project:-postgres}" --env-file .env -f docker/postgres/docker-compose.yml)
if "$sandbox"; then
  compose+=(-f docker/postgres/docker-compose.sandbox.yml)
fi
"${compose[@]}" config -q

python="$root/.venv/bin/python"
if [[ ! -x "$python" ]]; then
  command -v python3 >/dev/null || die "Install python3 and its venv package."
  python3 -m venv .venv
  install=true
fi

if "$install" || ! "$python" -c '
import uvicorn, fastapi, portalocker, langchain_google_genai
from elasticsearch import __version__
raise SystemExit(__version__[0] != 8)
' >/dev/null 2>&1; then
  "$python" -m pip install -r requirements.txt
fi
if "$install" || [[ ! -f DBMedic/node_modules/vite/bin/vite.js ]]; then
  npm --prefix DBMedic ci
fi

"${compose[@]}" up -d --wait --wait-timeout 120

api_pid=
ui_pid=
cleanup() {
  local pid
  for pid in "$api_pid" "$ui_pid"; do
    if [[ -n "$pid" ]]; then
      kill "$pid" 2>/dev/null || true
    fi
  done
  wait 2>/dev/null || true
}
trap cleanup EXIT
trap 'exit 130' INT
trap 'exit 143' TERM

# Local demos fall back when a provider fails, unless a mode is chosen explicitly.
if [[ -z "${DBMEDIC_INVESTIGATION_MODE:-}" ]] &&
  ! grep -Eq '^[[:space:]]*(export[[:space:]]+)?DBMEDIC_INVESTIGATION_MODE[[:space:]]*=' .env; then
  export DBMEDIC_INVESTIGATION_MODE=auto
fi

DBMEDIC_ENABLE_SIMULATION=1 "$python" -m uvicorn src.dbmedic.main:app --host 127.0.0.1 --port 8000 &
api_pid=$!

ready=false
for (( attempt = 0; attempt < 60; attempt++ )); do
  kill -0 "$api_pid" 2>/dev/null || die "FastAPI exited before becoming ready."
  if curl -fsS --max-time 1 http://127.0.0.1:8000/openapi.json >/dev/null 2>&1; then
    ready=true
    break
  fi
  sleep 1
done
"$ready" || die "FastAPI did not become ready on port 8000."

(cd "$root/DBMedic" && exec node node_modules/vite/bin/vite.js) &
ui_pid=$!
printf '\nDBMedic UI: http://localhost:3000\nAPI docs:   http://127.0.0.1:8000/docs\nKibana:     http://127.0.0.1:5601\n\n'

if wait -n "$api_pid" "$ui_pid"; then
  die "An application process exited. See the output above."
else
  exit "$?"
fi

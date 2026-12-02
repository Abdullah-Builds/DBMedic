"""FastAPI endpoints for PostgreSQL incidents and Elasticsearch evidence."""

from __future__ import annotations

import json
import os
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from pathlib import Path
from typing import Annotated, Any

from elasticsearch import Elasticsearch
from fastapi import Depends, FastAPI, HTTPException, Query, Request
from fastapi.middleware.cors import CORSMiddleware

from .agents.incidents import incident_from_record
from .api.routes.investigations import router as investigation_router
from .monitoring.elk_client import (
    default_since,
    make_client,
    normalize_event,
    search_events,
)

ROOT = Path(__file__).resolve().parents[2]
INCIDENTS_PATH = Path(
    os.getenv("FAULT_INJECTION_RECORD", ROOT / "data/fault_injections/incidents.jsonl")
)


@asynccontextmanager
async def lifespan(app: FastAPI):
    client = make_client()
    app.state.elasticsearch = client
    yield
    client.close()

app = FastAPI(
    title="DBMedic Incident API",
    description="PostgreSQL monitoring evidence for the AI investigation agent",
    version="1.0.0",
    lifespan=lifespan,
)

app.add_middleware(
    CORSMiddleware,
    allow_origins=[
        "http://localhost:3000",
        "http://127.0.0.1:3000",
        "http://localhost:5173",
        "http://127.0.0.1:5173",
    ],
    allow_methods=["GET", "POST"],
    allow_headers=["*"],
)

app.include_router(investigation_router)


def es_client(request: Request) -> Elasticsearch:
    return request.app.state.elasticsearch


@app.get("/")
async def root():
    return {"project": "DBMedic", "status": "running"}


@app.get("/health")
def health(client: Annotated[Elasticsearch, Depends(es_client)]) -> dict[str, str]:
    try:
        reachable = client.ping()
    except Exception as exc:
        raise HTTPException(
            status_code=503, detail="Elasticsearch unavailable"
        ) from exc
    if not reachable:
        raise HTTPException(status_code=503, detail="Elasticsearch unavailable")
    return {"status": "healthy"}


def with_normalized_incident(
    row: dict[str, Any], record: dict[str, Any]
) -> dict[str, Any]:
    try:
        incident = incident_from_record(record).model_dump(mode="json")
    except ValueError:
        incident = None
    return {**row, "normalized_incident": incident}


def log_with_incident(event: dict[str, Any]) -> dict[str, Any]:
    row = normalize_event(event)
    return with_normalized_incident(row, {
        "source": "elasticsearch",
        "incident_id": event.get("id"),
        "database": row["database"],
        "timestamp": row["timestamp"],
        "severity": row["severity"],
    })


@app.get("/api/v1/postgresql/logs")
def postgresql_logs(
    client: Annotated[Elasticsearch, Depends(es_client)],
    since: datetime | None = None,
    until: datetime | None = None,
    database: str | None = None,
    level: str | None = None,
    limit: int = Query(default=100, ge=1, le=500),
) -> dict[str, Any]:
    try:
        events = search_events(
            client,
            dataset="postgresql.log",
            level=level,
            since=since or default_since(),
            until=until,
            database=database,
            limit=limit,
        )
    except Exception as exc:
        raise HTTPException(
            status_code=503, detail="Elasticsearch query failed"
        ) from exc
    return {
        "count": len(events),
        "events": [log_with_incident(event) for event in events],
    }


@app.get("/api/v1/monitoring/events")
def monitoring_events(
    client: Annotated[Elasticsearch, Depends(es_client)],
    since: datetime | None = None,
    until: datetime | None = None,
    database: str | None = None,
    dataset: str | None = None,
    limit: int = Query(default=100, ge=1, le=500),
) -> dict[str, Any]:
    try:
        events = search_events(
            client,
            dataset=dataset,
            since=since or default_since(),
            until=until,
            database=database,
            limit=limit,
        )
    except Exception as exc:
        raise HTTPException(
            status_code=503, detail="Elasticsearch query failed"
        ) from exc
    return {"count": len(events), "events": events}


def read_injected_incidents() -> list[dict[str, Any]]:
    if not INCIDENTS_PATH.is_file():
        return []
    records = []
    with INCIDENTS_PATH.open(encoding="utf-8") as source:
        for line in source:
            if line.strip():
                records.append(json.loads(line))
    return records


@app.get("/api/v1/incidents")
def incidents(
    since: datetime | None = None,
    limit: int = Query(default=100, ge=1, le=500),
) -> dict[str, Any]:
    cutoff = since or default_since()
    if cutoff.tzinfo is None:
        cutoff = cutoff.replace(tzinfo=UTC)
    try:
        injected = read_injected_incidents()
    except Exception as exc:
        raise HTTPException(
            status_code=503, detail="Incident evidence unavailable"
        ) from exc

    results = [
        {
            "incident_id": record.get("incident_id"),
            "source": "fault_injection",
            "scenario": record.get("scenario"),
            "status": record.get("status"),
            "started_at": record.get("started_at"),
            "finished_at": record.get("finished_at"),
            "database": (record.get("target") or {}).get("database"),
            "error_message": record.get("error"),
            "details": {
                "parameters": record.get("parameters"),
                "symptoms": record.get("symptoms"),
            },
        }
        for record in injected
        if record.get("status") == "completed"
        and record.get("started_at")
        and datetime.fromisoformat(record["started_at"]).astimezone(UTC)
        >= cutoff.astimezone(UTC)
    ]
    results.sort(
        key=lambda item: item.get("started_at") or item.get("timestamp") or "",
        reverse=True,
    )
    return {
        "count": len(results),
        "incidents": [with_normalized_incident(row, row) for row in results[:limit]],
    }

"""
API routes for DBMedic.

Data sources (Elasticsearch not yet running):
  - Workload JSONL files under data/workload_runs/
  - Fault-injection JSONL under data/fault_injections/incidents.jsonl
"""
from __future__ import annotations

import asyncio
import glob
import json
from datetime import UTC, datetime, timedelta
from pathlib import Path

from fastapi import APIRouter, HTTPException, Query

router = APIRouter(prefix="/api/v1")

# ─── Helpers ──────────────────────────────────────────────────────────────────

DATA_ROOT = Path(__file__).resolve().parents[4] / "data"
WORKLOAD_GLOB = str(DATA_ROOT / "workload_runs" / "*.jsonl")
INCIDENTS_FILE = DATA_ROOT / "fault_injections" / "incidents.jsonl"


def _parse_ts(raw: str | None) -> datetime | None:
    if not raw:
        return None
    try:
        return datetime.fromisoformat(raw)
    except ValueError:
        return None


def _load_workload_records() -> list[dict]:
    """Load all workload JSONL records, newest files first."""
    files = sorted(glob.glob(WORKLOAD_GLOB), reverse=True)
    records: list[dict] = []
    for path in files:
        try:
            with open(path, encoding="utf-8") as fh:
                for line in fh:
                    line = line.strip()
                    if line:
                        try:
                            records.append(json.loads(line))
                        except json.JSONDecodeError:
                            pass
        except OSError:
            pass
    return records


def _since_dt(since: str | None) -> datetime:
    """Return the lower-bound datetime for filtering."""
    if since:
        try:
            return datetime.fromisoformat(since)
        except ValueError:
            raise HTTPException(status_code=422, detail="'since' must be an ISO-8601 datetime string")
    return datetime.now(UTC) - timedelta(hours=24)


def _load_incident_records(cutoff: datetime) -> list[dict]:
    """Load and filter fault-injection incident records."""
    incidents: list[dict] = []
    if not INCIDENTS_FILE.exists():
        return incidents

    try:
        with open(INCIDENTS_FILE, encoding="utf-8") as fh:
            for line in fh:
                line = line.strip()
                if not line:
                    continue
                try:
                    incident = json.loads(line)
                    ts = _parse_ts(incident.get("timestamp"))
                    if ts:
                        if ts.tzinfo is None:
                            ts = ts.replace(tzinfo=UTC)
                        if ts < cutoff:
                            continue
                    incident.setdefault("source", "fault_injection")
                    incident.setdefault("level", "error")
                    incidents.append(incident)
                except json.JSONDecodeError:
                    pass
    except OSError:
        pass
    return incidents


SLOW_QUERY_MS = 500


def _level_from_record(record: dict) -> str:
    """Derive a log level from a workload record."""
    if not record.get("success", True) or record.get("error"):
        return "error"
    latency = record.get("latency_ms", 0)
    if latency > SLOW_QUERY_MS:
        return "warning"
    return "info"


# ─── PostgreSQL logs ──────────────────────────────────────────────────────────

@router.get("/postgresql/logs")
async def postgresql_logs(
    limit: int = Query(default=100, ge=1, le=500),
    level: str | None = Query(default=None, description="Filter by log level: error, warning, info"),
    since: str | None = Query(default=None, description="ISO-8601 lower bound timestamp"),
):
    """
    Return PostgreSQL log events.

    Currently sourced from workload run JSONL files. Each workload query
    is normalised into a log entry: failed queries become 'error', slow
    queries (>1 s) become 'warning', successful queries become 'info'.
    """
    cutoff = _since_dt(since)
    records = _load_workload_records()

    logs: list[dict] = []
    for rec in records:
        ts = _parse_ts(rec.get("timestamp"))
        if ts and ts.tzinfo is None:
            ts = ts.replace(tzinfo=UTC)

        if ts and ts < cutoff:
            continue

        lvl = _level_from_record(rec)
        if level and lvl != level.lower():
            continue

        error_detail = rec.get("error") or ""
        latency = rec.get("latency_ms", 0)
        message = (
            f"{rec.get('query_type', 'query')} failed: {error_detail}"
            if error_detail
            else f"{rec.get('query_type', 'query')} completed in {latency:.1f} ms"
        )

        logs.append({
            "timestamp": rec.get("timestamp"),
            "level": lvl,
            "message": message,
            "query_type": rec.get("query_type"),
            "latency_ms": latency,
            "worker_id": rec.get("worker_id"),
            "success": rec.get("success", True),
            "source": "workload_generator",
        })

        if len(logs) >= limit:
            break

    return {"count": len(logs), "logs": logs}


# ─── Monitoring events ────────────────────────────────────────────────────────

DATASETS = {
    "postgresql.activity",
    "postgresql.bgwriter",
    "postgresql.database",
    "postgresql.locks",
    "postgresql.replication",
    "postgresql.stat_statements",
}


@router.get("/monitoring/events")
async def monitoring_events(
    limit: int = Query(default=100, ge=1, le=500),
    dataset: str | None = Query(default=None, description="Filter by dataset name"),
    since: str | None = Query(default=None, description="ISO-8601 lower bound timestamp"),
):
    """
    Return PostgreSQL monitoring events.

    When Elasticsearch is not running, this endpoint synthesises monitoring
    events from workload run data grouped by query type (mapped to ELK
    dataset names). Start Elastic Agent and configure the shipper to see
    real Elasticsearch-sourced events here.
    """
    if dataset and dataset not in DATASETS:
        raise HTTPException(
            status_code=422,
            detail=f"Unknown dataset '{dataset}'. Valid values: {sorted(DATASETS)}",
        )

    cutoff = _since_dt(since)
    records = _load_workload_records()

    # Map workload query types to plausible ELK dataset names
    TYPE_TO_DATASET = {
        "customer-order-history": "postgresql.activity",
        "product-analytics":      "postgresql.activity",
        "seller-analytics":       "postgresql.activity",
        "payment-analytics":      "postgresql.activity",
        "order-join":             "postgresql.activity",
        "database-read":          "postgresql.database",
        "database-write":         "postgresql.database",
    }

    events: list[dict] = []
    for rec in records:
        ts = _parse_ts(rec.get("timestamp"))
        if ts and ts.tzinfo is None:
            ts = ts.replace(tzinfo=UTC)

        if ts and ts < cutoff:
            continue

        mapped_ds = TYPE_TO_DATASET.get(rec.get("query_type", ""), "postgresql.activity")
        if dataset and mapped_ds != dataset:
            continue

        latency = rec.get("latency_ms", 0)
        events.append({
            "timestamp": rec.get("timestamp"),
            "dataset": mapped_ds,
            "query_type": rec.get("query_type"),
            "latency_ms": latency,
            "success": rec.get("success", True),
            "worker_id": rec.get("worker_id"),
            "message": (
                f"[{mapped_ds}] {rec.get('query_type')} — "
                f"{'ERROR' if not rec.get('success') else f'{latency:.0f} ms'}"
            ),
            "level": _level_from_record(rec),
            "source": "workload_generator",
        })

        if len(events) >= limit:
            break

    return {"count": len(events), "events": events}


# ─── Incidents ────────────────────────────────────────────────────────────────

@router.get("/incidents")
async def incidents(
    limit: int = Query(default=100, ge=1, le=500),
    since: str | None = Query(default=None, description="ISO-8601 lower bound timestamp"),
):
    """
    Return detected incidents.

    Reads from data/fault_injections/incidents.jsonl when present (written
    by the fault injection engine). Also surfaces any failed workload queries
    as synthetic incidents so the dashboard is populated during development.
    """
    cutoff = _since_dt(since)
    all_incidents = await asyncio.to_thread(_load_incident_records, cutoff)

    # 2. Failed or slow workload queries as synthetic incidents
    for rec in _load_workload_records():
        if all_incidents and len(all_incidents) >= limit:
            break

        is_failure = not rec.get("success", True) or bool(rec.get("error"))
        latency = rec.get("latency_ms", 0)
        is_slow = latency > SLOW_QUERY_MS

        if not is_failure and not is_slow:
            continue

        ts = _parse_ts(rec.get("timestamp"))
        if ts:
            if ts.tzinfo is None:
                ts = ts.replace(tzinfo=UTC)
            if ts < cutoff:
                continue

        if is_failure:
            all_incidents.append({
                "timestamp": rec.get("timestamp"),
                "level": "error",
                "severity": "error",
                "type": "query_failure",
                "message": (
                    f"Query failed: {rec.get('query_type', 'unknown')} — "
                    f"{rec.get('error', 'no error detail')}"
                ),
                "query_type": rec.get("query_type"),
                "latency_ms": latency,
                "worker_id": rec.get("worker_id"),
                "source": "workload_generator",
            })
        else:
            all_incidents.append({
                "timestamp": rec.get("timestamp"),
                "level": "warning",
                "severity": "warning",
                "type": "slow_query",
                "message": (
                    f"Slow query ({latency:.1f} ms): {rec.get('query_type', 'unknown')}"
                ),
                "query_type": rec.get("query_type"),
                "latency_ms": latency,
                "worker_id": rec.get("worker_id"),
                "source": "workload_generator",
            })

    # Sort newest first and apply limit
    all_incidents.sort(
        key=lambda x: x.get("timestamp") or "",
        reverse=True,
    )
    all_incidents = all_incidents[:limit]

    return {"count": len(all_incidents), "incidents": all_incidents}

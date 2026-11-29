"""Serve bounded historical PostgreSQL observations over MCP stdio."""

import os
import re
from typing import Annotated, Literal

import httpx
from mcp.server.fastmcp import FastMCP
from pydantic import Field

from .common import ToolObservation, observation

server = FastMCP("dbmedic-monitoring")
Limit = Annotated[int, Field(ge=1, le=25)]


async def search(path: str, limit: int, **filters) -> list[dict]:
    params = {
        "database": os.environ["DBMEDIC_TARGET_DATABASE"],
        "since": os.environ["DBMEDIC_WINDOW_START"],
        "until": os.environ["DBMEDIC_WINDOW_END"],
        "limit": limit + 1,
        **{name: value for name, value in filters.items() if value is not None},
    }
    async with httpx.AsyncClient(base_url=os.environ["DBMEDIC_EVIDENCE_URL"], timeout=4, trust_env=False) as client:
        response = await client.get(path, params=params)
        response.raise_for_status()
        return response.json()["events"]


@server.tool()
async def search_logs(level: Literal["error", "warning", "info"] | None = None, limit: Limit = 15) -> ToolObservation:
    """Retrieve PostgreSQL log observations in the configured incident window."""
    events = await search("/api/v1/postgresql/logs", limit, level=level)
    rows = []
    truncated = len(events) > limit
    for row in events[:limit]:
        raw_message = str(row.get("error_message") or "")
        # Drop multiline details and statement text, which can include row values.
        message = raw_message.splitlines()[0] if raw_message else ""
        message = re.split(r"(?:statement|execute[^:]*|parameters|detail|context):", message,
                           maxsplit=1, flags=re.IGNORECASE)[0].strip()
        message = re.sub(r"""'[^']*'|"[^"]*"|\b[0-9a-f]{32}\b""", "[redacted]", message,
                         flags=re.IGNORECASE)
        if not message:
            message = "[statement text omitted]"
        truncated |= len(message) > 500
        rows.append({
            "id": row["event"]["id"], "timestamp": row["timestamp"],
            "severity": row["severity"], "message": message[:500],
        })
    return observation("elasticsearch", os.environ["DBMEDIC_TARGET_DATABASE"], truncated=truncated, rows=rows)


@server.tool()
async def search_events(dataset: Literal["postgresql.activity", "postgresql.database"], limit: Limit = 15) -> ToolObservation:
    """Retrieve historical PostgreSQL activity or per-database counters for the incident."""
    events = await search("/api/v1/monitoring/events", limit, dataset=dataset)
    fields = ("pid", "state", "waiting", "wait_event", "wait_event_type", "connections",
              "transactions", "blocks", "rows", "deadlocks")
    rows = []
    for row in events[:limit]:
        metrics = row.get("postgresql", {}).get(dataset.split(".")[1], {})
        rows.append({
            "id": row["id"], "timestamp": row["@timestamp"], "dataset": dataset,
            **{key: metrics[key] for key in fields if key in metrics},
        })
    return observation("elasticsearch", os.environ["DBMEDIC_TARGET_DATABASE"], truncated=len(events) > limit, rows=rows)


if __name__ == "__main__":
    server.run()

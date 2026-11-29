"""Elasticsearch access for PostgreSQL monitoring data."""

from __future__ import annotations

import os
from datetime import UTC, datetime, timedelta
from typing import Any

from elasticsearch import Elasticsearch

INDEX_PATTERN = os.getenv("ELASTICSEARCH_INDEX", "dbmedic-postgresql.*-*")


def make_client() -> Elasticsearch:
    return Elasticsearch(os.getenv("ELASTICSEARCH_URL", "http://localhost:9200"))


def search_events(
    client: Elasticsearch,
    *,
    dataset: str | None = None,
    level: str | None = None,
    since: datetime | None = None,
    until: datetime | None = None,
    database: str | None = None,
    limit: int = 100,
) -> list[dict[str, Any]]:
    filters: list[dict[str, Any]] = []
    if dataset:
        filters.append({"term": {"data_stream.dataset": dataset}})
    if level:
        filters.append({"term": {"log.level": level.lower()}})
    if since:
        filters.append({"range": {"@timestamp": {"gte": since.isoformat()}}})

    if until:
        filters.append({"range": {"@timestamp": {"lte": until.isoformat()}}})
    if database:
        filters.append({"bool": {"should": [
            {"term": {field: database}} for field in (
                "postgresql.log.database", "postgresql.log.database.keyword",
                "postgresql.activity.database.name", "postgresql.database.name", "database.name",
            )
        ], "minimum_should_match": 1}})

    response = client.search(
        index=INDEX_PATTERN,
        query={"bool": {"filter": filters}},
        sort=[{"@timestamp": {"order": "desc", "unmapped_type": "date"}}],
        size=limit,
        ignore_unavailable=True,
    )
    return [
        {**hit.get("_source", {}), "id": hit.get("_id")}
        for hit in response.get("hits", {}).get("hits", [])
    ]


def normalize_event(event: dict[str, Any]) -> dict[str, Any]:
    postgresql = event.get("postgresql") or {}
    database = postgresql.get("log", {}).get("database") or event.get("database", {}).get("name")
    message = postgresql.get("message") or event.get("message") or event.get("error", {}).get("message")
    return {
        "timestamp": event.get("@timestamp"),
        "database": database,
        "severity": postgresql.get("severity") or event.get("log", {}).get("level"),
        "error_message": message,
        "dataset": (event.get("data_stream") or {}).get("dataset") or event.get("event", {}).get("dataset"),
        "event": event,
    }


def default_since() -> datetime:
    return datetime.now(UTC) - timedelta(hours=24)

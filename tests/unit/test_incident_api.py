import json
from datetime import UTC, datetime
from unittest.mock import Mock

import pytest
from fastapi.testclient import TestClient

from src.dbmedic.main import app, es_client


class FakeElasticsearch:
    def search(self, **kwargs):
        return {
            "hits": {
                "hits": [
                    {
                        "_id": "log-1",
                        "_source": {
                            "@timestamp": "2026-11-28T10:00:00Z",
                            "data_stream": {"dataset": "postgresql.log"},
                            "postgresql": {
                                "severity": "ERROR",
                                "message": "deadlock detected",
                                "log": {"database": "postgres"},
                            },
                            "log": {"level": "error"},
                        },
                    }
                ]
            }
        }


@pytest.mark.parametrize(
    ("ping_result", "status_code", "body"),
    [
        (True, 200, {"status": "healthy"}),
        (False, 503, {"detail": "Elasticsearch unavailable"}),
        (RuntimeError("ping failed"), 503, {"detail": "Elasticsearch unavailable"}),
    ],
)
def test_health_reports_elasticsearch_availability(monkeypatch, ping_result, status_code, body):
    fake = Mock()
    if isinstance(ping_result, Exception):
        fake.ping.side_effect = ping_result
    else:
        fake.ping.return_value = ping_result
    monkeypatch.setitem(app.dependency_overrides, es_client, lambda: fake)

    with TestClient(app) as client:
        response = client.get("/health")

    assert response.status_code == status_code
    assert response.json() == body
    fake.ping.assert_called_once_with()


def test_investigation_preflight_allows_browser_post():
    with TestClient(app) as client:
        response = client.options(
            "/api/v1/investigations",
            headers={
                "Origin": "http://localhost:3000",
                "Access-Control-Request-Method": "POST",
                "Access-Control-Request-Headers": "content-type",
            },
        )

    assert response.status_code == 200
    assert response.headers["access-control-allow-origin"] == "http://localhost:3000"
    assert "POST" in response.headers["access-control-allow-methods"]


def test_incidents_only_returns_completed_fault_records(tmp_path, monkeypatch):
    record_path = tmp_path / "incidents.jsonl"
    records = [
        {
            "incident_id": "fault-123",
            "scenario": "lock-contention",
            "target": {"database": "postgres"},
            "parameters": {"duration_seconds": 3},
            "started_at": datetime.now(UTC).isoformat(),
            "finished_at": datetime.now(UTC).isoformat(),
            "status": "completed",
            "symptoms": {"wait_event_type": "Lock"},
        },
        {
            "incident_id": "failed-fault-456",
            "scenario": "connection-saturation",
            "target": {"database": "postgres"},
            "started_at": datetime.now(UTC).isoformat(),
            "finished_at": datetime.now(UTC).isoformat(),
            "status": "failed",
            "error": "capacity check failed",
        },
    ]
    record_path.write_text("truncated {\n" + "".join(json.dumps(record) + "\n" for record in records), encoding="utf-8")
    monkeypatch.setattr("src.dbmedic.main.INCIDENTS_PATH", record_path)
    with TestClient(app) as client:
        response = client.get("/api/v1/incidents")
    assert response.status_code == 200
    body = response.json()
    assert body["count"] == 1
    assert body["incidents"][0]["incident_id"] == "fault-123"
    assert body["incidents"][0]["source"] == "fault_injection"
    assert body["incidents"][0]["scenario"] == "lock-contention"
    assert body["incidents"][0]["database"] == "postgres"
    normalized = body["incidents"][0]["normalized_incident"]
    assert normalized["database"] == "postgres"
    assert datetime.fromisoformat(normalized["window"]["start"]) == datetime.fromisoformat(records[0]["started_at"])
    assert datetime.fromisoformat(normalized["window"]["end"]) == datetime.fromisoformat(records[0]["finished_at"])
    assert normalized["evidence"] == [{"source": "fault_injection", "source_id": "fault-123"}]
    assert normalized["symptoms"] == []
    assert {"scenario", "parameters", "details"}.isdisjoint(normalized)


def test_postgresql_logs_query_elasticsearch():
    fake = FakeElasticsearch()
    app.dependency_overrides[es_client] = lambda: fake
    try:
        with TestClient(app) as client:
            response = client.get("/api/v1/postgresql/logs?level=error")
        assert response.status_code == 200
        row = response.json()["events"][0]
        assert row["database"] == "postgres"
        normalized = row["normalized_incident"]
        assert normalized["window"] == {"start": row["timestamp"], "end": row["timestamp"]}
        assert normalized["evidence"] == [{"source": "elasticsearch", "source_id": "log-1"}]
    finally:
        app.dependency_overrides.clear()


def test_logs_keep_rows_that_cannot_be_normalized(monkeypatch):
    monkeypatch.setattr("src.dbmedic.main.search_events", lambda *args, **kwargs: [
        {"id": "untimed", "message": "timestamp absent"},
    ])
    with TestClient(app) as client:
        response = client.get("/api/v1/postgresql/logs")
    assert response.status_code == 200
    assert response.json()["events"][0]["normalized_incident"] is None

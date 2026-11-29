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


def test_incidents_returns_fault_records_and_elasticsearch_errors(tmp_path, monkeypatch):
    record_path = tmp_path / "incidents.jsonl"
    record_path.write_text(
        json.dumps(
            {
                "incident_id": "fault-123",
                "scenario": "lock-contention",
                "target": {"database": "postgres"},
                "parameters": {"duration_seconds": 3},
                "started_at": datetime.now(UTC).isoformat(),
                "finished_at": datetime.now(UTC).isoformat(),
                "status": "completed",
                "symptoms": {"wait_event_type": "Lock"},
            }
        )
        + "\n",
        encoding="utf-8",
    )
    monkeypatch.setattr("src.dbmedic.main.INCIDENTS_PATH", record_path)
    app.dependency_overrides[es_client] = lambda: FakeElasticsearch()
    try:
        with TestClient(app) as client:
            response = client.get("/api/v1/incidents")
        assert response.status_code == 200
        body = response.json()
        assert body["count"] == 2
        injected = next(item for item in body["incidents"] if item["source"] == "fault_injection")
        assert injected["scenario"] == "lock-contention"
        assert injected["database"] == "postgres"
        logged = next(item for item in body["incidents"] if item["source"] == "elasticsearch")
        assert logged["error_message"] == "deadlock detected"
        assert logged["timestamp"] == "2026-11-28T10:00:00Z"
    finally:
        app.dependency_overrides.clear()


def test_postgresql_logs_query_elasticsearch():
    fake = FakeElasticsearch()
    app.dependency_overrides[es_client] = lambda: fake
    try:
        with TestClient(app) as client:
            response = client.get("/api/v1/postgresql/logs?level=error")
        assert response.status_code == 200
        assert response.json()["events"][0]["database"] == "postgres"
    finally:
        app.dependency_overrides.clear()

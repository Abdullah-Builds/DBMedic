import asyncio
import json
from datetime import UTC, datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from threading import Thread
from urllib.parse import parse_qs, urlsplit

from src.dbmedic.deployment.observer import monitor_recovery
from src.dbmedic.deployment.probe import LookupSample


def test_recovery_observer_uses_real_monitoring_mcp_and_scoped_window():
    requests = []

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            parsed = urlsplit(self.path)
            query = parse_qs(parsed.query)
            requests.append((parsed.path, query))
            assert query["database"] == ["dbmedic_test"]
            assert query["since"] == ["2026-01-01T00:00:00+00:00"]
            assert query["until"] == ["2026-01-01T00:05:00+00:00"]
            if parsed.path == "/api/v1/monitoring/events":
                assert query["dataset"] == ["postgresql.activity"]
                events = [{
                    "id": "activity-event-1",
                    "@timestamp": "2026-01-01T00:02:00Z",
                    "postgresql": {"activity": {"pid": 123, "state": "active"}},
                }]
            else:
                assert parsed.path == "/api/v1/postgresql/logs"
                assert query["level"] == ["error"]
                events = []
            payload = json.dumps({"events": events}).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(payload)

        def log_message(self, *_):
            return

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        thread = Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            report = asyncio.run(monitor_recovery(
                deployment_id="deployment-1",
                incident_id="incident-1",
                database="dbmedic_test",
                evidence_url=f"http://127.0.0.1:{server.server_port}",
                deployed_at=datetime(2026, 1, 1, 0, 0, tzinfo=UTC),
                observation_seconds=300,
                before=LookupSample(p95_ms=100, samples=20, matched_rows=7),
                after=LookupSample(p95_ms=75, samples=20, matched_rows=7),
                expected_improvement_percent=10,
            ))
        finally:
            server.shutdown()
            thread.join()

    assert report.status == "recovered"
    assert report.tool_calls == ("search_events", "search_logs")
    assert report.telemetry_event_ids == ("activity-event-1",)
    assert report.evidence_references[0].source_id == "activity-event-1"
    assert {path for path, _ in requests} == {
        "/api/v1/monitoring/events", "/api/v1/postgresql/logs",
    }
    assert all(query["limit"] == ["26"] for _, query in requests)

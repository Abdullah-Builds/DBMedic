import asyncio
import json
import os
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from threading import Thread
from urllib.parse import parse_qs, urlsplit

import psycopg
import pytest

from src.dbmedic.agents.tools.client import open_tools


@pytest.fixture
def evidence_server():
    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            url = urlsplit(self.path)
            query = parse_qs(url.query)
            assert url.path == "/api/v1/postgresql/logs"
            assert query["database"] == ["dbmedic_test"]
            assert query["until"] == ["2026-01-01T00:10:00Z"]
            payload = json.dumps({"events": [{
                "timestamp": "2026-01-01T00:00:00Z", "severity": "ERROR",
                "error_message": "deadlock detected", "event": {"id": "doc-1"},
            }]}).encode()
            self.send_response(200)
            self.end_headers()
            self.wfile.write(payload)

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        thread = Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            yield f"http://127.0.0.1:{server.server_port}"
        finally:
            server.shutdown()
            thread.join()


def environments(url, dsn):
    return {
        "monitoring": {
            "DBMEDIC_EVIDENCE_URL": url, "DBMEDIC_TARGET_DATABASE": "dbmedic_test",
            "DBMEDIC_WINDOW_START": "2026-01-01T00:00:00Z",
            "DBMEDIC_WINDOW_END": "2026-01-01T00:10:00Z",
        },
        "postgres": {
            "DBMEDIC_TARGET_DATABASE": "dbmedic_test", "DBMEDIC_SCHEMA": "public",
            "DBMEDIC_DIAGNOSTIC_DSN": dsn,
        },
    }


def test_real_mcp_stdio_discovery_and_monitoring_call(evidence_server):
    async def run():
        async with asyncio.timeout(25):
            async with open_tools("dbmedic_test", environments(evidence_server, "")) as tools:
                assert "lock_waits" in tools.sessions
                result = await tools.call("search_logs", {"limit": 2, "level": "error"})
                assert result.data["rows"][0]["id"] == "doc-1"
                assert result.source == "elasticsearch"
                assert not result.truncated
    asyncio.run(run())


def test_postgres_mcp_and_role_permissions(evidence_server):
    dsn = os.getenv("DBMEDIC_TEST_DIAGNOSTIC_DSN")
    if not dsn:
        pytest.skip("Diagnostic fixture DSN is not configured")
    with (
        psycopg.connect(dsn, autocommit=True) as conn,
        pytest.raises((psycopg.errors.InsufficientPrivilege, psycopg.errors.ReadOnlySqlTransaction)),
    ):
        conn.execute("SET default_transaction_read_only = off")
        conn.execute("DELETE FROM public.olist_orders_dataset")

    async def run():
        async with asyncio.timeout(25):
            async with open_tools("dbmedic_test", environments(evidence_server, dsn)) as tools:
                overview = await tools.call("database_overview", {})
                assert overview.data["usable_slots"] > 0
                indexes = await tools.call("list_indexes", {"relation": "olist_orders_dataset"})
                assert indexes.data["rows"][0]["valid"]
                plan = await tools.call("explain_lookup", {"lookup": "order_by_id", "value": "0" * 32})
                assert "Node Type" in plan.data["plan"]
                await tools.call("active_queries", {})
                await tools.call("lock_waits", {})
    asyncio.run(run())

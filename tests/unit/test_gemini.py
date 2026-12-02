"""Run the real Gemini client against a local server to check what it sends."""

import asyncio
import json
from http.server import BaseHTTPRequestHandler, HTTPServer
from threading import Thread

import pytest
from langchain_google_genai import ChatGoogleGenerativeAI

from src.dbmedic.agents.context import DatabaseTarget, build_context
from src.dbmedic.agents.graph import investigate
from src.dbmedic.agents.nodes.investigate import Ledger
from src.dbmedic.agents.schemas import Incident
from src.dbmedic.agents.tools.common import observation

INCIDENT = Incident.model_validate({
    "incident_id": "lab-1", "source": "fault_injection", "database": "dbmedic_test",
    "window": {"start": "2026-01-01T00:00:00Z"},
})


class Tools:
    def __init__(self):
        self.sessions = {"active_queries": None}
        self.definitions = [{"type": "function", "function": {
            "name": "active_queries", "description": "List queries", "parameters": {
                "type": "object", "properties": {
                    "limit": {"anyOf": [{"type": "integer"}, {"type": "null"}], "default": None},
                },
            },
        }}]

    async def call(self, name, args):
        return observation("postgresql", INCIDENT.database, rows=[1])


@pytest.fixture
def run_gemini():
    def run(replies):
        requests = []

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_POST(self):
                requests.append(json.loads(self.rfile.read(int(self.headers["content-length"]))))
                status, part = replies[min(len(requests), len(replies)) - 1]
                body = json.dumps(
                    {"candidates": [{"content": {"role": "model", "parts": [part]}, "finishReason": "STOP"}]}
                    if status == 200 else {"error": {"code": status, "message": "Private", "status": "FAILED"}}
                ).encode()
                self.send_response(status)
                self.send_header("content-type", "application/json")
                self.send_header("content-length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

        server = HTTPServer(("127.0.0.1", 0), Handler)
        Thread(target=server.serve_forever, daemon=True).start()
        try:
            model = ChatGoogleGenerativeAI(
                model="gemini-3.8-flash", google_api_key="fixture", max_retries=1,
                base_url=f"http://127.0.0.1:{server.server_port}",
            )
            context = build_context(INCIDENT, targets={INCIDENT.database: DatabaseTarget(schema_name="public")})
            return asyncio.run(investigate(context, model, Tools(), Ledger(), provider="Gemini")), requests
        finally:
            server.shutdown()
            server.server_close()
    return run


def test_gemini_runs_tools_and_returns_a_structured_report(run_gemini):
    result, requests = run_gemini([
        (200, {"functionCall": {"name": "active_queries", "args": {}}, "thoughtSignature": "c2ln"}),
        (200, {"text": "DONE"}),
        (200, {"text": json.dumps({"status": "inconclusive", "missing_evidence": ["More samples"]})}),
    ])
    assert result.report.status == "inconclusive"
    assert result.report.missing_evidence == ("More samples",)
    assert [entry.outcome for entry in result.trace] == ["ok"]
    # Gemini needs its signature back with the tool result.
    assert "c2ln" in json.dumps(requests[1])
    assert requests[2]["generationConfig"]["responseMimeType"] == "application/json"


@pytest.mark.parametrize("status,reason", [
    (429, "Gemini rate limit reached."),
    (403, "Gemini request failed with HTTP 403. Check the API key."),
])
def test_gemini_failures_are_named(run_gemini, status, reason):
    result, _ = run_gemini([(status, {})])
    assert result.completion_reason == reason
    assert "Private" not in result.model_dump_json()

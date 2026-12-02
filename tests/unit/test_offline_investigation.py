import asyncio
import json
from contextlib import asynccontextmanager

import httpx
import pytest
from fastapi.testclient import TestClient
from openai import APIConnectionError, APIStatusError

from src.dbmedic.api.routes import investigations as routes
from src.dbmedic.main import app
from src.dbmedic.verification.validator import APPROVED_SQL

START, END = "2026-01-01T00:00:00Z", "2026-01-01T00:00:01Z"
INCIDENT = {
    "incident_id": "lab-9", "source": "fault_injection", "database": "dbmedic_test",
    "window": {"start": START, "end": END},
}
BEFORE = {"Plan": {"Node Type": "Bitmap Heap Scan", "Relation Name": "incident_rows", "Plans": [{
    "Node Type": "Bitmap Index Scan", "Index Name": "incident_rows_lookup_idx",
    "Index Cond": "(lookup_key = '42'::smallint)",
}]}}
AFTER = {"Plan": {"Node Type": "Seq Scan", "Relation Name": "incident_rows"}}
STEPS = ["recorded_earlier_plan", "recorded_incident_plan", "recorded_measurements"]


def status_error(code):
    response = httpx.Response(code, request=httpx.Request("POST", "https://groq.invalid"))
    return APIStatusError("Private provider text", response=response, body={"code": "tool_use_failed"})


class BrokenModel:
    def __init__(self, error):
        self.error = error

    def bind_tools(self, *args, **kwargs):
        return self

    async def ainvoke(self, messages):
        if self.error is None:
            await asyncio.sleep(60)
        raise self.error


class Tools:
    def __init__(self):
        self.definitions = []
        self.sessions = {}


@pytest.fixture
def stream(tmp_path, monkeypatch):
    def run(mode, model=None, symptoms=None, tools_start=True, deadline=60):
        record = {
            "incident_id": "lab-9", "scenario": "missing-index", "status": "completed",
            "target": {"database": "dbmedic_test"}, "started_at": START, "finished_at": END,
            "symptoms": symptoms or {"baseline_plan": BEFORE, "plan": AFTER},
        }
        path = tmp_path / "incidents.jsonl"
        path.write_text(json.dumps(record) + "\n", encoding="utf-8")

        @asynccontextmanager
        async def open_tools(*args):
            if not tools_start:
                raise RuntimeError("private startup detail")
            yield Tools()

        config = routes.Settings(
            target_database="dbmedic_test", investigation_mode=mode, diagnostic_dsn="unused",
            evidence_url="http://localhost:8000", model="fixture", deadline_seconds=deadline,
        )
        monkeypatch.setenv("FAULT_INJECTION_RECORD", str(path))
        monkeypatch.setattr("src.dbmedic.agents.offline.STEP_SECONDS", 0)
        monkeypatch.setattr(routes, "open_tools", open_tools)
        monkeypatch.setitem(app.dependency_overrides, routes.settings, lambda: config)
        monkeypatch.setitem(app.dependency_overrides, routes.chat_model, lambda: model)
        with TestClient(app) as client:
            response = client.post("/api/v1/investigations/stream", json={"incident": INCIDENT})
        assert "rivate" not in response.text
        return [json.loads(line) for line in response.text.splitlines() if line]
    return run


def test_offline_mode_replays_visible_steps(stream):
    events = stream("offline")
    assert [event["tool"] for event in events if event["type"] == "tool_started"] == STEPS
    assert events[-2]["type"] == "report_started"
    result = events[-1]["result"]
    assert result["mode"] == "offline"
    assert result["report"]["status"] == "diagnosed"
    assert APPROVED_SQL.fullmatch(result["report"]["remediation"]["sql"])
    assert "42" not in json.dumps(result["evidence"])


@pytest.mark.parametrize("options", [
    {"model": BrokenModel(status_error(429))},
    {"model": BrokenModel(status_error(400))},
    {"model": BrokenModel(status_error(401))},
    {"model": BrokenModel(status_error(503))},
    {"model": BrokenModel(APIConnectionError(request=httpx.Request("POST", "https://groq.invalid")))},
    {"model": BrokenModel(None), "deadline": 1},
    {"model": BrokenModel(RuntimeError()), "tools_start": False},
    {"model": None},
], ids=["rate-limit", "rejected", "unauthorized", "outage", "connection", "deadline", "tools", "no-key"])
def test_auto_mode_falls_back_on_every_failure(stream, options):
    result = stream("auto", **options)[-1]["result"]
    assert result["mode"] == "offline"
    assert result["report"]["status"] == "diagnosed"
    assert "Switched to an offline replay" in result["completion_reason"]
    assert [entry["tool"] for entry in result["trace"]] == STEPS


def test_groq_mode_never_replays(stream):
    assert stream("groq", BrokenModel(status_error(400)))[-1]["status"] == 502
    assert stream("groq", BrokenModel(status_error(429)))[-1]["result"]["mode"] == "live"


@pytest.mark.parametrize("symptoms", [
    {"baseline_plan": BEFORE, "plan": BEFORE}, {"plan": AFTER}, {"wait_event_type": "Lock"},
])
def test_unsupported_measurements_stay_inconclusive(stream, symptoms):
    report = stream("offline", symptoms=symptoms)[-1]["result"]["report"]
    assert report["status"] == "inconclusive"
    assert report["remediation"] is None

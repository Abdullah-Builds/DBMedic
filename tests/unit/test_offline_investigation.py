import asyncio
import json
from contextlib import asynccontextmanager

import httpx
import pytest
from fastapi.testclient import TestClient
from langchain_core.messages import AIMessage
from langchain_openai import ChatOpenAI
from openai import APIConnectionError, APIStatusError

from src.dbmedic.agents.context import DatabaseTarget, build_context
from src.dbmedic.agents.graph import ModelDiagnosis, investigate
from src.dbmedic.agents.nodes.investigate import Ledger
from src.dbmedic.agents.schemas import Incident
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
    def run(mode, model=None, symptoms=None, tools_start=True, deadline=60, gemini=None, openrouter=None):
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
        monkeypatch.delenv("GEMINI_API_KEY", raising=False)
        monkeypatch.delenv("OPENROUTER_API_KEY", raising=False)
        if openrouter is not None:
            monkeypatch.setenv("OPENROUTER_API_KEY", "fixture")
            monkeypatch.setattr(routes, "ChatOpenAI", lambda **kwargs: openrouter)
        monkeypatch.setitem(app.dependency_overrides, routes.chat_model, lambda: model)
        if gemini is not None:
            monkeypatch.setenv("GEMINI_API_KEY", "fixture")
            monkeypatch.setattr(routes, "ChatGoogleGenerativeAI", lambda **kwargs: gemini)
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


class WorkingModel(BrokenModel):
    def __init__(self):
        super().__init__(None)

    async def ainvoke(self, messages):
        return AIMessage(content="DONE")

    def with_structured_output(self, *args, **kwargs):
        class Report:
            async def ainvoke(self, messages):
                return ModelDiagnosis(status="inconclusive", missing_evidence=("More samples",))
        return Report()


@pytest.mark.parametrize("groq,deadline", [
    (BrokenModel(status_error(429)), 60), (BrokenModel(status_error(400)), 60), (BrokenModel(None), 4), (None, 60),
], ids=["rate-limit", "rejected", "slow", "no-groq-key"])
def test_auto_mode_tries_gemini_before_replaying(stream, groq, deadline):
    result = stream("auto", groq, gemini=WorkingModel(), deadline=deadline)[-1]["result"]
    assert result["mode"] == "live"
    assert ("Switched to Gemini." in result["completion_reason"]) is (groq is not None)


def test_replay_names_each_provider_failure(stream):
    error = RuntimeError("Private provider text")
    error.__cause__ = type("GoogleError", (Exception,), {"code": 403})()
    result = stream("auto", BrokenModel(status_error(429)), gemini=BrokenModel(error))[-1]["result"]
    assert result["mode"] == "offline"
    assert "Groq rate limit reached. Gemini request failed with HTTP 403." in result["completion_reason"]


def test_groq_mode_never_uses_gemini(stream):
    events = stream("groq", BrokenModel(status_error(400)), gemini=WorkingModel())
    assert events[-1]["status"] == 502


def test_openrouter_runs_after_groq_and_gemini_fail(stream):
    result = stream(
        "auto", BrokenModel(status_error(429)), gemini=BrokenModel(status_error(503)), openrouter=WorkingModel(),
    )[-1]["result"]
    assert result["mode"] == "live"
    assert result["completion_reason"].startswith(
        "Groq rate limit reached. Gemini request failed with HTTP 503. Switched to OpenRouter."
    )


def test_openrouter_rejection_is_named_before_replaying(stream):
    result = stream("auto", None, openrouter=BrokenModel(status_error(400)))[-1]["result"]
    assert result["mode"] == "offline"
    assert result["completion_reason"].startswith("OpenRouter could not generate a valid tool call.")


def test_openrouter_request_format():
    requests = []

    def respond(request):
        body = json.loads(request.content)
        requests.append(body)
        content = json.dumps({
            "status": "inconclusive", "root_cause_hypothesis": None, "confidence": None,
            "supporting_evidence_ids": [], "alternative_explanations": [],
            "missing_evidence": ["More samples"], "remediation": None,
        }) if "response_format" in body else "DONE"
        return httpx.Response(200, json={
            "id": "fixture", "object": "chat.completion", "created": 0, "model": "fixture",
            "choices": [{"index": 0, "finish_reason": "stop", "message": {"role": "assistant", "content": content}}],
        })

    async def run():
        async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
            model = ChatOpenAI(
                model="fixture", api_key="fixture", max_tokens=8192, http_async_client=client,
                base_url="https://openrouter.invalid/api/v1",
            )
            incident = Incident.model_validate(INCIDENT)
            context = build_context(incident, targets={incident.database: DatabaseTarget(schema_name="public")})
            return await investigate(context, model, Tools(), Ledger(), provider="OpenRouter")

    result = asyncio.run(run())
    assert result.report.missing_evidence == ("More samples",)
    assert "parallel_tool_calls" not in requests[0]
    assert requests[1]["response_format"]["json_schema"]["strict"] is True
    assert requests[1]["max_completion_tokens"] == 8192

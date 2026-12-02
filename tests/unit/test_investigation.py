import asyncio
import json
from contextlib import asynccontextmanager

import httpx
import pytest
from fastapi.testclient import TestClient
from langchain_core.messages import AIMessage
from langchain_openai import ChatOpenAI

from src.dbmedic.agents.context import DatabaseTarget, build_context
from src.dbmedic.agents.graph import (
    REPORT_MAX_TOKENS,
    ModelDiagnosis,
    complete_or_partial,
    investigate,
)
from src.dbmedic.agents.nodes.investigate import Ledger
from src.dbmedic.agents.recorded import recorded_observation
from src.dbmedic.agents.schemas import Incident
from src.dbmedic.agents.tools.common import observation
from src.dbmedic.api.routes.investigations import (
    Settings,
    chat_model,
    progress_lines,
    settings,
)
from src.dbmedic.main import app

INCIDENT = Incident.model_validate({
    "incident_id": "lab-1", "source": "fault_injection", "database": "dbmedic_test",
    "window": {"start": "2026-01-01T00:00:00Z"},
})


class Tools:
    def __init__(self):
        self.definitions = []
        self.sessions = {"active_queries": None, "lock_waits": None}

    async def call(self, name, args):
        return observation("postgresql", INCIDENT.database, rows=[{"wait_event_type": "Lock"}])


class Model:
    def __init__(self, evidence_id):
        self.evidence_id = evidence_id
        self.calls = 0

    def bind_tools(self, *args, **kwargs):
        return self

    async def ainvoke(self, messages):
        assert "olist_orders_dataset" in messages[1].content
        assert "scenario" not in json.loads(messages[1].content)["incident"]
        self.calls += 1
        if self.calls == 1:
            name = "active_queries"
        elif self.calls == 2:
            assert json.loads(messages[-1].content)["data"]["rows"][0]["wait_event_type"] == "Lock"
            name = "lock_waits"
        else:
            return AIMessage(content="Evidence collected")
        return AIMessage(content="", tool_calls=[{"name": name, "args": {}, "id": str(self.calls)}])

    def with_structured_output(self, *args, **kwargs):
        return self.Report(self.evidence_id)

    class Report:
        def __init__(self, evidence_id):
            self.evidence_id = evidence_id

        async def ainvoke(self, messages):
            return ModelDiagnosis(
                status="diagnosed", root_cause_hypothesis="An open transaction blocks another session.",
                confidence="medium", supporting_evidence_ids=(self.evidence_id,),
                remediation={"action": "Review the blocking transaction with its owner.",
                             "rationale": "Completing that transaction could release the lock.",
                             "verification_steps": ["Check whether the blocked session resumes."]},
            )


def test_multistep_graph_validates_citations():
    context = build_context(INCIDENT, targets={INCIDENT.database: DatabaseTarget(schema_name="public")})
    result = asyncio.run(investigate(context, Model("ev-2"), Tools(), Ledger()))
    assert [step.tool for step in result.trace] == ["active_queries", "lock_waits"]
    assert result.report.status == "diagnosed"
    assert result.evidence["ev-2"].target == INCIDENT.database
    invalid = asyncio.run(investigate(context, Model("invented"), Tools(), Ledger()))
    assert invalid.report.status == "partial"
    assert not invalid.report.supporting_evidence_ids


def test_graph_honors_call_budget():
    context = build_context(INCIDENT, targets={INCIDENT.database: DatabaseTarget(schema_name="public")})
    result = asyncio.run(investigate(context, Model("ev-1"), Tools(), Ledger(), budget=1))
    assert len(result.trace) == 1
    assert "budget" in result.completion_reason


def test_investigation_api_validates_target_and_configuration(monkeypatch):
    monkeypatch.setenv("DBMEDIC_TARGET_DATABASE", "")
    config = Settings(
        target_database="another_database", diagnostic_dsn="unused",
        evidence_url="http://localhost:8000", model="unused",
    )
    payload = {"incident": INCIDENT.model_dump(mode="json")}
    with TestClient(app) as client:
        assert client.post("/api/v1/investigations", json=payload).status_code == 503
        monkeypatch.setitem(app.dependency_overrides, settings, lambda: config)
        monkeypatch.setitem(app.dependency_overrides, chat_model, lambda: Model("ev-1"))
        assert client.post("/api/v1/investigations", json=payload).status_code == 422
        payload["incident"]["window"]["start"] = "2026-01-01T00:00:00"
        assert client.post("/api/v1/investigations", json=payload).status_code == 422


@pytest.mark.parametrize("stage", ["reasoning", "synthesis"])
def test_groq_rejection_is_reported_as_http_502(monkeypatch, caplog, stage):
    requests = []

    def respond(request):
        requests.append(json.loads(request.content))
        if stage == "synthesis" and len(requests) == 1:
            return httpx.Response(200, json={
                "id": "fixture", "object": "chat.completion", "model": "fixture-model",
                "choices": [{
                    "index": 0, "finish_reason": "tool_calls",
                    "message": {"role": "assistant", "tool_calls": [{
                        "id": "call-1", "type": "function",
                        "function": {"name": "active_queries", "arguments": "{}"},
                    }]},
                }],
            })
        return httpx.Response(400, headers={"x-request-id": "req-fixture"}, json={
            "error": {
                "code": "tool_use_failed", "param": "tools[0].function.parameters",
                "message": "Private echoed prompt", "failed_generation": "Private generated data",
            },
        })

    @asynccontextmanager
    async def open_fixture_tools(*args):
        tools = Tools()
        tools.definitions = [{
            "type": "function", "function": {
                "name": "active_queries", "parameters": {"type": "object", "properties": {}},
            },
        }]
        yield tools

    config = Settings(
        target_database=INCIDENT.database, diagnostic_dsn="unused",
        evidence_url="http://localhost:8000", model="fixture-model", tool_budget=1,
    )
    model = ChatOpenAI(
        model=config.model, api_key="fixture", max_retries=0,
        base_url="https://groq.invalid/openai/v1",
        http_async_client=httpx.AsyncClient(transport=httpx.MockTransport(respond)),
    )
    monkeypatch.setattr("src.dbmedic.api.routes.investigations.open_tools", open_fixture_tools)
    monkeypatch.setitem(app.dependency_overrides, settings, lambda: config)
    monkeypatch.setitem(app.dependency_overrides, chat_model, lambda: model)
    with TestClient(app) as client:
        response = client.post("/api/v1/investigations", json={"incident": INCIDENT.model_dump(mode="json")})
    asyncio.run(model.http_async_client.aclose())

    assert response.status_code == 502
    detail = response.json()["detail"]
    assert detail["stage"] == stage
    assert detail["upstream_status"] == 400
    assert detail["provider_code"] == "tool_use_failed"
    assert detail["rejected_parameter"] == "tools[0].function.parameters"
    assert detail["request_id"] == "req-fixture"
    assert detail["investigation_id"] in caplog.text
    assert "Private" not in response.text + caplog.text
    assert len(requests) == (1 if stage == "reasoning" else 2)
    assert requests[0]["tools"][0]["function"]["name"] == "active_queries"
    if stage == "synthesis":
        assert "tools" not in requests[1]
        assert requests[1]["max_completion_tokens"] == REPORT_MAX_TOKENS
        assert requests[1]["response_format"]["type"] == "json_schema"
        assert requests[1]["response_format"]["json_schema"]["strict"] is True
        tool_message = next(message for message in requests[1]["messages"] if message["role"] == "tool")
        assert tool_message["tool_call_id"] == "call-1"


def run_with(tools, ledger, **options):
    context = build_context(INCIDENT, targets={INCIDENT.database: DatabaseTarget(schema_name="public")})
    return asyncio.run(investigate(context, Model("ev-1"), tools, ledger, **options))


def test_collection_limit_still_produces_a_report():
    class SlowTools(Tools):
        async def call(self, name, args):
            if name == "lock_waits":
                await asyncio.sleep(30)
            return await super().call(name, args)

    async def run():
        context = build_context(INCIDENT, targets={INCIDENT.database: DatabaseTarget(schema_name="public")})
        return await investigate(
            context, Model("ev-1"), SlowTools(), Ledger(),
            collect_until=asyncio.get_running_loop().time() + 0.5,
        )

    result = asyncio.run(run())
    assert result.report.status == "diagnosed"
    assert "time limit" in result.completion_reason
    assert [entry.outcome for entry in result.trace] == ["ok", "interrupted"]


def test_progress_reports_each_call_before_its_outcome():
    events = []
    result = run_with(Tools(), Ledger(events.append))
    assert [event["type"] for event in events] == [
        "tool_started", "tool_finished", "tool_started", "tool_finished", "report_started",
    ]
    assert [event["index"] for event in events[:4]] == [0, 0, 1, 1]
    assert events[1]["entry"] == result.trace[0].model_dump(mode="json")


@pytest.fixture
def fixture_api(monkeypatch):
    @asynccontextmanager
    async def open_fixture_tools(*args):
        yield Tools()

    config = Settings(
        target_database=INCIDENT.database, diagnostic_dsn="unused",
        evidence_url="http://localhost:8000", model="fixture-model", tool_budget=3,
    )
    monkeypatch.setattr("src.dbmedic.api.routes.investigations.open_tools", open_fixture_tools)
    monkeypatch.setitem(app.dependency_overrides, settings, lambda: config)
    monkeypatch.setitem(app.dependency_overrides, chat_model, lambda: Model("ev-1"))


def test_stream_ends_with_the_complete_result(fixture_api):
    with TestClient(app) as client:
        response = client.post(
            "/api/v1/investigations/stream", json={"incident": INCIDENT.model_dump(mode="json")},
        )
    events = [json.loads(line) for line in response.text.splitlines() if line]
    assert events[0]["type"] == "tool_started"
    assert events[-1]["type"] == "result"
    assert len(events[-1]["result"]["trace"]) == 2


def test_stream_reports_tool_startup_failure(fixture_api, monkeypatch):
    @asynccontextmanager
    async def broken_tools(*args):
        raise RuntimeError("private startup detail")
        yield

    monkeypatch.setattr("src.dbmedic.api.routes.investigations.open_tools", broken_tools)
    with TestClient(app) as client:
        response = client.post(
            "/api/v1/investigations/stream", json={"incident": INCIDENT.model_dump(mode="json")},
        )
    assert json.loads(response.text) == {
        "type": "error", "status": 503, "detail": "Diagnostic MCP tools could not start",
    }


def test_closing_the_stream_cancels_the_investigation(monkeypatch):
    cancelled = []

    async def endless(context, environments, config, model, ledger):
        ledger.start("active_queries", {})
        try:
            await asyncio.sleep(60)
        finally:
            cancelled.append(True)

    monkeypatch.setattr("src.dbmedic.api.routes.investigations.execute", endless)

    async def run():
        lines = progress_lines((None, None), None, None)
        assert json.loads(await anext(lines))["type"] == "tool_started"
        await lines.aclose()
        await asyncio.sleep(0)

    asyncio.run(run())
    assert cancelled


def test_recorded_measurements_omit_labels(tmp_path, monkeypatch):
    plan = {"Execution Time": 2.9, "Plan": {
        "Node Type": "Seq Scan", "Relation Name": "incident_rows", "Filter": "(lookup_key = '42'::smallint)",
    }}
    record = {
        "incident_id": "lab-2", "scenario": "missing-index", "status": "completed",
        "target": {"database": "dbmedic_test"}, "parameters": {"lookup_key": 42},
        "started_at": "2026-01-01T00:00:00Z", "finished_at": "2026-01-01T00:00:01Z",
        "symptoms": {"plan": plan, "baseline_plan": plan, "index_present": False, "cleanup": "rolled back"},
    }
    path = tmp_path / "incidents.jsonl"
    path.write_text("broken line\n" + json.dumps(record) + "\n", encoding="utf-8")
    monkeypatch.setenv("FAULT_INJECTION_RECORD", str(path))
    incident = Incident.model_validate({
        "incident_id": "lab-2", "source": "fault_injection", "database": "dbmedic_test",
        "window": {"start": record["started_at"], "end": record["finished_at"]},
    })
    recorded = recorded_observation(incident)
    text = recorded.model_dump_json()
    assert recorded.data["incident_plan"]["plan"]["Node Type"] == "Seq Scan"
    assert "{{incident_table}}" in text
    for hidden in ("missing-index", "index_present", "cleanup", "42"):
        assert hidden not in text
    assert recorded_observation(incident.model_copy(update={"database": "other"})) is None
    result = run_with(Tools(), Ledger(), recorded=recorded)
    assert result.evidence["ev-1"] == recorded
    assert set(result.evidence) == {"ev-1", "ev-2", "ev-3"}


def test_incomplete_diagnosis_is_kept_as_partial():
    kept = complete_or_partial(ModelDiagnosis(
        status="diagnosed", root_cause_hypothesis="A lookup lost its index.", confidence="high",
    ))
    assert kept.status == "partial"
    assert kept.root_cause_hypothesis == "A lookup lost its index."
    assert "supporting_evidence_ids, remediation" in kept.missing_evidence[0]


def test_truncated_report_is_named_in_the_partial_result():
    def respond(request):
        reporting = "response_format" in json.loads(request.content)
        return httpx.Response(200, json={
            "id": "fixture", "object": "chat.completion", "created": 0, "model": "fixture-model",
            "choices": [{
                "index": 0, "finish_reason": "length" if reporting else "stop",
                "message": {"role": "assistant", "content": '{"status":' if reporting else "DONE"},
            }],
        })

    async def run():
        async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
            model = ChatOpenAI(
                model="fixture-model", api_key="fixture", max_retries=0,
                base_url="https://groq.invalid/openai/v1", http_async_client=client,
            )
            tools = Tools()
            tools.definitions = []
            context = build_context(INCIDENT, targets={INCIDENT.database: DatabaseTarget(schema_name="public")})
            return await investigate(context, model, tools, Ledger())

    result = asyncio.run(run())
    assert result.report.status == "partial"
    assert result.completion_reason == "The model's report was cut off at its token limit."

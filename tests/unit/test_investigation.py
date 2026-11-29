import asyncio
import json

from fastapi.testclient import TestClient
from langchain_core.messages import AIMessage

from src.dbmedic.agents.context import DatabaseTarget, build_context
from src.dbmedic.agents.graph import ModelDiagnosis, investigate
from src.dbmedic.agents.nodes.investigate import Ledger
from src.dbmedic.agents.schemas import Incident
from src.dbmedic.agents.tools.common import observation
from src.dbmedic.api.routes.investigations import Settings, chat_model, settings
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

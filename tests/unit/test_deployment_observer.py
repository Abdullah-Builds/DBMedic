import asyncio
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest
from langchain_core.messages import AIMessage, HumanMessage, SystemMessage, ToolMessage

from src.dbmedic.agents.tools.common import ToolObservation
from src.dbmedic.deployment.observer import (
    MAX_TOOL_CALLS,
    MonitoringClient,
    _selector_graph,
    assess_recovery,
)
from src.dbmedic.deployment.probe import LookupSample


def observation(database, rows, *, truncated=False):
    return ToolObservation(
        source="elasticsearch",
        target=database,
        captured_at=datetime(2026, 1, 1, 0, 5, tzinfo=UTC),
        truncated=truncated,
        data={"rows": rows},
    )


def report(*, telemetry_rows=None, error_rows=None, errors_truncated=False, **overrides):
    deployed_at = datetime(2026, 1, 1, 0, 0, tzinfo=UTC)
    arguments = {
        "deployment_id": "deployment-1",
        "incident_id": "incident-1",
        "database": "dbmedic",
        "deployed_at": deployed_at,
        "observation_end": deployed_at + timedelta(minutes=5),
        "ingestion_grace_seconds": 30,
        "before": LookupSample(p95_ms=100, samples=20, matched_rows=7),
        "after": LookupSample(p95_ms=75, samples=20, matched_rows=7),
        "expected_improvement_percent": 10,
        "telemetry": observation("dbmedic", telemetry_rows or [{
            "id": "activity-1", "timestamp": "2026-01-01T00:02:00Z",
        }]),
        "errors": observation("dbmedic", error_rows or [], truncated=errors_truncated),
        "tools_called": ("search_events", "search_logs"),
    }
    arguments.update(overrides)
    return assess_recovery(**arguments)


def test_recovery_uses_fresh_scoped_evidence_and_measured_lookup():
    result = report()

    assert result.status == "recovered"
    assert result.telemetry_event_ids == ("activity-1",)
    assert result.error_event_ids == ()
    assert result.evidence_references[0].target_database == "dbmedic"
    assert result.evidence_references[0].event_at == datetime(2026, 1, 1, 0, 2, tzinfo=UTC)
    assert result.observation_end == datetime(2026, 1, 1, 0, 5, tzinfo=UTC)


def test_fresh_error_is_a_regression_even_when_latency_improves():
    result = report(error_rows=[{
        "id": "error-1", "timestamp": "2026-01-01T00:03:00Z",
    }])

    assert result.status == "regressed"
    assert result.error_event_ids == ("error-1",)


@pytest.mark.parametrize(
    "changes",
    [
        {"telemetry_rows": [{"id": "stale", "timestamp": "2025-12-31T23:59:59Z"}]},
        {"errors_truncated": True},
        {"after": LookupSample(p95_ms=75, samples=19, matched_rows=7)},
        {"after": LookupSample(p95_ms=75, samples=20, matched_rows=8)},
        {"observation_matured": False},
    ],
)
def test_incomplete_window_or_incomparable_evidence_is_inconclusive(changes):
    result = report(**changes)

    assert result.status == "inconclusive"
    assert result.missing_evidence


def test_stale_error_logs_cannot_be_mistaken_for_a_clean_window():
    result = report(error_rows=[{
        "id": "stale-error", "timestamp": "2025-12-31T23:59:59Z",
    }])

    assert result.status == "inconclusive"
    assert any("stale" in item for item in result.missing_evidence)


def test_wrong_monitoring_target_is_rejected_before_scoring():
    with pytest.raises(ValueError, match="monitoring evidence target"):
        report(telemetry=observation("other-db", [{
            "id": "activity-1", "timestamp": "2026-01-01T00:02:00Z",
        }]))


def test_langgraph_selector_preserves_tool_call_history_and_fixed_arguments():
    class FakeSession:
        def __init__(self):
            self.calls = []

        async def call_tool(self, name, arguments):
            self.calls.append((name, arguments))
            data = {"rows": [{
                "id": f"{name}-event", "timestamp": "2026-01-01T00:02:00Z",
            }]}
            envelope = ToolObservation(
                source="elasticsearch",
                target="dbmedic",
                captured_at=datetime(2026, 1, 1, 0, 5, tzinfo=UTC),
                data=data,
            )
            return SimpleNamespace(isError=False, structuredContent=envelope.model_dump(mode="json"))

    class FakeModel:
        def __init__(self):
            self.input_histories = []

        def bind_tools(self, _definitions, *, parallel_tool_calls):
            assert parallel_tool_calls is False
            return self

        async def ainvoke(self, messages):
            self.input_histories.append(messages)
            call_number = len(self.input_histories)
            if call_number == 1:
                assert isinstance(messages[0], SystemMessage)
                assert isinstance(messages[1], HumanMessage)
                return AIMessage(content="", tool_calls=[{
                    "name": "search_events", "args": {"dataset": "postgresql.database", "limit": 1},
                    "id": "activity-call", "type": "tool_call",
                }])
            if call_number == 2:
                assert isinstance(messages[-1], ToolMessage)
                assert messages[-1].name == "search_events"
                assert messages[-1].tool_call_id == "activity-call"
                return AIMessage(content="", tool_calls=[{
                    "name": "search_logs", "args": {"level": "warning", "limit": 1},
                    "id": "logs-call", "type": "tool_call",
                }])
            pytest.fail("The graph must stop at its two-call evidence budget")

    session = FakeSession()
    model = FakeModel()
    client = MonitoringClient(session, "dbmedic")
    definitions = [
        {"type": "function", "function": {"name": "search_events", "parameters": {}}},
        {"type": "function", "function": {"name": "search_logs", "parameters": {}}},
    ]

    state = asyncio.run(_selector_graph(model, client, definitions).ainvoke({
        "messages": [
            SystemMessage(content="Choose evidence tools only."),
            HumanMessage(content="Check this deployment."),
        ],
        "remaining": MAX_TOOL_CALLS,
        "stop": None,
    }, config={"recursion_limit": 8}))

    assert session.calls == [
        ("search_events", {"dataset": "postgresql.activity", "limit": 25}),
        ("search_logs", {"level": "error", "limit": 25}),
    ]
    assert len(model.input_histories) == 2
    assert isinstance(model.input_histories[1][0], SystemMessage)
    assert isinstance(model.input_histories[1][1], HumanMessage)
    assert isinstance(state["messages"][-1], ToolMessage)
    assert state["messages"][-1].name == "search_logs"
    assert state["stop"] == "Recovery evidence call budget reached."

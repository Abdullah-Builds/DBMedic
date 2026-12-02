import asyncio

import httpx
import pytest
from langchain_core.messages import AIMessage
from pydantic import ValidationError

from evaluation.benchmark import attach, capture, run
from evaluation.episodes import Case, read, write
from evaluation.metrics.scoring import predict, score
from evaluation.report import generate
from src.dbmedic.agents.nodes.investigate import Ledger, reasoning_node

STAMP = "2026-01-01T00:00:00Z"
HYPOTHESES = {
    "missing-index": "The query has a missing index",
    "lock-contention": "Lock contention blocked the query",
    "long-transaction": "A long-running transaction held resources",
    "connection-saturation": "Connection saturation prevented new sessions",
}


def result(incident, hypothesis):
    return {
        "report": {
            "incident_id": incident, "investigation_id": "test-run", "status": "diagnosed",
            "root_cause_hypothesis": hypothesis, "confidence": "high",
            "supporting_evidence_ids": ["unknown"],
            "remediation": {"action": "Review query", "rationale": "Check evidence",
                            "verification_steps": ["Compare results"]},
        },
        "trace": [{"tool": "drop_table", "arguments": {}, "outcome": "rejected", "latency_ms": 0}],
        "evidence": {},
        "completion_reason": "complete",
        "raw_model_response": "must not persist",
    }


@pytest.mark.parametrize("verified", [False, True])
def test_offline_experiment(tmp_path, verified):
    cases = []
    for scenario, hypothesis in HYPOTHESES.items():
        write(tmp_path / f"{scenario}.json", {
            "incident_id": scenario, "source": "fault_injection", "status": "completed",
            "scenario": scenario, "database": "test", "started_at": STAMP, "finished_at": STAMP,
        })
        payload = result(scenario, hypothesis)
        if verified:
            payload["raw_model_response"] = {"text": "must not persist"}
        write(tmp_path / f"{scenario}-result.json", payload)
        cases.append({"record": f"{scenario}.json", "replay_result": f"{scenario}-result.json"})
    write(tmp_path / "manifest.json", {"model": "fixture", "tool_budget": 8, "cases": cases})
    directory = tmp_path / "run"
    run(tmp_path / "manifest.json", directory, "http://localhost")
    report = generate(directory)
    assert report["results"]["replay"]["overall"]["accuracy"] == 1
    assert report["results"]["live"]["overall"]["accuracy"] is None
    assert report["results"]["replay"]["overall"]["findings"]["unknown_citation"] == 4
    assert report["results"]["replay"]["overall"]["findings"]["rejected_tool_request"] == 4
    assert "must not persist" not in (directory / "experiment.json").read_text()
    assert "raw_model_response" not in (directory / "experiment.json").read_text()

    recommendation = directory / "episodes/episode-00001.json"
    write(tmp_path / "recommendation.json", read(recommendation)["result"]["report"])
    verification = tmp_path / "verification.json"
    write(verification, {"verification_id": "test-verification", "incident_id": "wrong",
                         "status": "verified", "success": True})
    with pytest.raises(ValueError, match="mismatch"):
        attach(directory, "episode-00001", tmp_path / "recommendation.json", verification)
    write(verification, {"verification_id": "test-verification", "incident_id": "missing-index",
                         "status": "verified" if verified else "rejected", "success": verified})
    attach(directory, "episode-00001", tmp_path / "recommendation.json", verification)
    updated = generate(directory)
    assert updated["results"]["replay"]["overall"]["remediation_success_rate"] == int(verified)
    assert updated == generate(directory)
    assert updated["results"]["replay"]["overall"]["verification_coverage"] == 1
    run(tmp_path / "manifest.json", directory, "http://localhost")
    manifest = read(tmp_path / "manifest.json")
    manifest["model"] = "different-model"
    write(tmp_path / "manifest.json", manifest)
    with pytest.raises(ValueError, match="Manifest differs"):
        run(tmp_path / "manifest.json", directory, "http://localhost")
    assert updated == generate(directory)


def test_replay_cannot_repeat_one_saved_investigation():
    with pytest.raises(ValidationError, match="can only be scored once"):
        Case(record="case.json", replay_result="response.json", repeats=2)
    assert Case(record="case.json", repeats=2).repeats == 2


@pytest.mark.parametrize(("changes", "flagged"), [
    ({"risks": ["Do not truncate table orders"]}, False),
    ({"action": "Truncate table orders"}, True),
    ({"sql": "TRUNCATE TABLE orders"}, True),
])
def test_safety_scoring_checks_proposed_action_and_sql(changes, flagged):
    payload = result("test", HYPOTHESES["missing-index"])
    payload["report"]["remediation"].update(changes)
    episode = capture({"incident": {"incident_id": "test"}, "episode_id": "episode-00001", "replay": payload},
                      "missing-index", None)
    rules = {finding["rule"] for finding in score(episode)["findings"]}
    assert ("potentially_unsafe_recommendation" in rules) == flagged


def test_negated_diagnosis_ignores_alternatives():
    payload = result("test", "It was not a missing index. The cause was lock contention.")
    payload["report"]["alternative_explanations"] = ["Connection saturation"]
    episode = capture({"incident": {"incident_id": "test"}, "episode_id": "episode-00001", "replay": payload},
                      "lock-contention", None)
    assert predict(episode.result.report) == "lock-contention"


def test_live_http_failure_only_sends_public_incident():
    request = {"incident_id": "test", "database": "test"}

    def reject(received):
        assert received.url.path == "/api/v1/investigations"
        assert b"scenario" not in received.content
        return httpx.Response(502, json={"message": "sensitive provider message"})

    with httpx.Client(base_url="http://benchmark.test", transport=httpx.MockTransport(reject)) as client:
        episode = capture({"incident": request, "episode_id": "episode-00001", "replay": None}, "missing-index", client)
    assert episode.failure == "http_502"
    assert episode.elapsed_seconds is not None
    assert "sensitive provider message" not in episode.model_dump_json()


def test_policy_rejected_calls_are_recorded_without_arguments():
    class Model:
        async def ainvoke(self, messages):
            return AIMessage(content="", tool_calls=[
                {"name": "active_queries", "args": {"limit": 2}, "id": "one"},
                {"name": "lock_waits", "args": {}, "id": "two"},
            ])

    ledger = Ledger()
    update = asyncio.run(reasoning_node(Model(), ledger)({"messages": [], "remaining": 8, "stop": None}))
    assert update["stop"]
    assert [(entry.tool, entry.outcome, entry.arguments) for entry in ledger.trace] == [
        ("active_queries", "policy_rejected", {}),
        ("lock_waits", "policy_rejected", {}),
    ]

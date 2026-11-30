"""Regression coverage for durable deployment monitoring outcomes."""

import base64
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

from src.dbmedic.deployment import __main__ as deployment_cli
from src.dbmedic.deployment.controller import (
    DeploymentController,
    DeploymentSafetyError,
)


def test_monitoring_persists_inconclusive_when_receipt_index_drifted():
    artifact = SimpleNamespace(
        incident_id="incident-1",
        verify_signature=lambda _keys: None,
    )

    class Registry:
        def get(self, _verification_id):
            return artifact

    class Store:
        def get(self, _deployment_id):
            return {"receipt": {"index_oid": 17}, "verification_id": "verification-1"}

        def audit(self, deployment_id, event_type, *, principal=None, details=None):
            self.audit_event = (deployment_id, event_type, principal, details)

        def set_monitoring(self, _deployment_id, value):
            self.saved = value.copy()
            return self.saved

    controller = object.__new__(DeploymentController)
    controller.config = SimpleNamespace(database="dbmedic", trusted_verifier_keys={})
    controller.registry = Registry()
    controller.store = Store()

    def drifted(_deployment_id):
        raise DeploymentSafetyError("Committed index identity or definition no longer matches receipt")

    controller.assert_receipt_index = drifted
    report = {
        "deployment_id": "deployment-1",
        "incident_id": "incident-1",
        "target_database": "dbmedic",
        "status": "recovered",
        "reason": "Latency improved and no fresh database errors were observed.",
        "missing_evidence": [],
    }

    persisted = controller.record_monitoring("deployment-1", report)

    assert persisted["status"] == "inconclusive"
    assert "index OID and definition" in persisted["missing_evidence"][-1]
    assert controller.store.saved == persisted
    assert controller.store.audit_event[1] == "index_postcondition_failed"


def test_cli_monitor_returns_the_persisted_report_and_defers_index_drift_check(monkeypatch):
    deployment_id = "deployment-1"
    probe = {"query_template": "equality-lookup-v1", "column": "lookup_key", "value": 42}
    config = {
        "database": "dbmedic",
        "target_id": "cluster-1/dbmedic",
        "evidence_url": "http://127.0.0.1:8000",
        "verifier_keys": {"verifier": base64.b64encode(bytes(32)).decode("ascii")},
        "recovery_probe": {
            "role": "dbmedic_deployment_probe",
            "schema": "dbmedic_managed",
            "table": "deployment_fixture",
            "column": "lookup_key",
            "observation_seconds": 1,
            "ingestion_grace_seconds": 0,
        },
    }
    plan = SimpleNamespace(
        verification_id="verification-1", change_digest="digest-1", target_id="cluster-1/dbmedic",
    )
    artifact = SimpleNamespace(
        incident_id="incident-1",
        source_target_id="cluster-1/dbmedic",
        change=SimpleNamespace(digest="digest-1"),
        verification=SimpleNamespace(lookup_probe=SimpleNamespace(model_dump=lambda **_kwargs: probe)),
        verify_signature=lambda _keys: None,
    )
    committed_at = (datetime.now(UTC) - timedelta(minutes=2)).isoformat()
    record = {
        "plan": {},
        "receipt": {"committed_at": committed_at},
        "baseline": {
            "workload": deployment_cli.probe_digest(config),
            "probe": probe,
            "sample": {"p95_ms": 20, "samples": 20, "matched_rows": 5},
        },
        "state": "pending_monitoring",
    }

    class Store:
        def get(self, _deployment_id):
            return record

    class Registry:
        def get(self, _verification_id):
            return artifact

    persisted_report = {"deployment_id": deployment_id, "status": "inconclusive", "reason": "Index drift."}

    class Controller:
        def assert_receipt_index(self, _deployment_id):
            raise AssertionError("The CLI must defer drift handling to durable monitoring persistence")

        def record_monitoring(self, received_id, report):
            assert received_id == deployment_id
            assert report["status"] == "recovered"
            return persisted_report

    monkeypatch.setattr(
        deployment_cli.contracts.DeploymentPlan,
        "model_validate",
        classmethod(lambda _cls, _value: plan),
    )
    monkeypatch.setattr(
        deployment_cli,
        "run_probe",
        lambda *_args: SimpleNamespace(p95_ms=15, samples=20, matched_rows=5),
    )

    async def fake_monitor_recovery(**_kwargs):
        return {"deployment_id": deployment_id, "status": "recovered"}

    monkeypatch.setattr(deployment_cli, "monitor_recovery", fake_monitor_recovery)
    result = deployment_cli.monitor(Controller(), Store(), Registry(), deployment_id, config)

    assert result is persisted_report

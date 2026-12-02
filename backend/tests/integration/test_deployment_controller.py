"""Exercise the controlled writer against a disposable PostgreSQL service."""

import os
import subprocess
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from pathlib import Path
from uuid import uuid4

import psycopg
import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from psycopg.conninfo import conninfo_to_dict, make_conninfo

from src.dbmedic.deployment.contracts import (
    OperatorApproval,
    RollbackApproval,
    VerificationArtifact,
)
from src.dbmedic.deployment.controller import (
    ArtifactRegistry,
    ControllerConfig,
    DeploymentController,
)
from src.dbmedic.deployment.signing import sign_payload
from src.dbmedic.deployment.store import DeploymentStore


@pytest.fixture
def controller_fixture(tmp_path):
    dsn = os.getenv("DBMEDIC_DEPLOYMENT_TEST_ADMIN_DSN")
    if not dsn:
        pytest.skip("Requires disposable PostgreSQL")
    password = uuid4().hex
    with psycopg.connect(dsn, autocommit=True) as admin:
        cluster_id, database = admin.execute(
            "SELECT system_identifier::text, current_database() FROM pg_control_system()"
        ).fetchone()
        admin.execute("CREATE SCHEMA dbmedic_managed")
        admin.execute("CREATE TABLE dbmedic_managed.deployment_fixture (lookup_key integer, payload text)")
        admin.execute(
            "INSERT INTO dbmedic_managed.deployment_fixture SELECT n % 1000, 'row' FROM generate_series(1, 5000) n"
        )
    script = Path(__file__).resolve().parents[2] / "docker/postgres/provision-deployment.psql"
    connect = conninfo_to_dict(dsn)
    environment = os.environ | {
        "PGHOST": connect["host"], "PGPORT": connect.get("port", "5432"),
        "PGDATABASE": connect["dbname"], "PGUSER": connect["user"], "PGPASSWORD": connect.get("password", ""),
        "DBMEDIC_DEPLOYMENT_CONTROLLER_PASSWORD": password,
        "DBMEDIC_DEPLOYMENT_PROBE_PASSWORD": uuid4().hex,
    }
    subprocess.run([
        "psql", "-X", "-v", "managed_schema=dbmedic_managed",
        "-v", "managed_table=deployment_fixture", "-f", str(script),
    ], env=environment, check=True, timeout=20)
    writer_dsn = make_conninfo(dsn, user="dbmedic_controller", password=password)
    verifier = Ed25519PrivateKey.generate()
    operator = Ed25519PrivateKey.generate()
    config = ControllerConfig(
        dsn=writer_dsn, database=database, target_id=f"{cluster_id}/{database}", system_identifier=cluster_id,
        allowed_relations={"dbmedic_managed.deployment_fixture": {"lookup_key"}},
        trusted_verifier_keys={"verifier": verifier.public_key()},
        trusted_operator_keys={"operator": operator.public_key()},
    )
    store = DeploymentStore(writer_dsn)
    controller = DeploymentController(config, ArtifactRegistry(tmp_path), store)
    controller.initialize()
    return controller, config, verifier, operator, tmp_path, dsn


def test_signed_deploy_and_approval_boundary(controller_fixture):
    controller, config, verifier, operator, directory, dsn = controller_fixture
    now = datetime.now(UTC)
    verification_id = str(uuid4())
    measurement = {"p95_latency_ms": 10, "sample_count": 25, "workload_id": "registered-lookup"}
    fingerprint = controller.fingerprint("dbmedic_managed", "deployment_fixture")
    artifact = sign_payload(VerificationArtifact, {
        "verification_id": verification_id, "incident_id": "missing-index",
        "source_target_id": config.target_id, "sandbox_snapshot_id": str(uuid4()),
        "completed_at": now - timedelta(seconds=1), "expires_at": now + timedelta(minutes=5),
        "change": {
            "operation": "create_index", "template_version": "btree-index-v1",
            "schema_name": "dbmedic_managed", "table_name": "deployment_fixture",
            "index_name": "deployment_fixture_lookup_idx", "columns": ["lookup_key"],
            "tested_sql": 'CREATE INDEX "deployment_fixture_lookup_idx" ON "dbmedic_managed"."deployment_fixture" USING btree ("lookup_key")',
            "expected_schema_fingerprint": fingerprint,
        },
        "verification": {
            "lookup_probe": {"query_template": "equality-lookup-v1", "column": "lookup_key", "value": 42},
            "outcome": "passed", "symptom_resolved": True, "integrity_passed": True,
            "regression_passed": True, "before": measurement, "after": measurement | {"p95_latency_ms": 5},
            "evidence": [{"source": "workload", "source_id": "lookup-baseline",
                          "observed_at": now, "summary": "Lookup improved"}],
        },
    }, private_key=verifier, key_id="verifier")
    (directory / f"{verification_id}.json").write_text(artifact.model_dump_json(), encoding="utf-8")
    plan = controller.prepare(verification_id)
    with pytest.raises((ValueError, RuntimeError), match="(?i)approv"):
        controller.apply(plan.deployment_id)
    approval = sign_payload(OperatorApproval, {
        "deployment_id": plan.deployment_id, "target_id": plan.target_id, "verification_id": verification_id,
        "change_digest": plan.change_digest, "operation": "create_index", "issued_at": now,
        "expires_at": now + timedelta(minutes=2), "nonce": uuid4().hex, "principal": "operator",
    }, private_key=operator, key_id="operator")
    with pytest.raises(ValueError, match="baseline"):
        controller.approve(approval)
    controller.record_probe_baseline(plan.deployment_id, {
        "sample": {"p95_ms": 10, "samples": 20, "matched_rows": 5},
        "probe": artifact.verification.lookup_probe.model_dump(mode="json"),
        "workload": "a" * 64,
    })
    controller.approve(approval)
    with ThreadPoolExecutor(max_workers=2) as workers:
        first, second = list(workers.map(controller.apply, [plan.deployment_id] * 2))
    assert first == second
    with psycopg.connect(dsn) as conn:
        assert conn.execute("SELECT 'dbmedic_managed.deployment_fixture_lookup_idx'::regclass IS NOT NULL").fetchone()[0]

    preview = controller.rollback_preview(plan.deployment_id)
    assert preview["safe_to_rollback"]
    rollback_approval = sign_payload(RollbackApproval, {
        **{name: preview[name] for name in (
            "deployment_id", "target_id", "index_oid", "index_schema", "index_name",
            "index_definition_digest", "policy_version",
        )},
        "issued_at": datetime.now(UTC), "expires_at": datetime.now(UTC) + timedelta(minutes=2),
        "nonce": uuid4().hex, "principal": "operator",
    }, private_key=operator, key_id="operator")
    controller.rollback(plan.deployment_id, rollback_approval)
    with psycopg.connect(dsn) as conn:
        assert conn.execute(
            "SELECT to_regclass('dbmedic_managed.deployment_fixture_lookup_idx') IS NULL"
        ).fetchone()[0]
    assert controller.status(plan.deployment_id)["state"] == "rolled_back"

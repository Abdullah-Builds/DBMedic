import base64
from datetime import UTC, datetime, timedelta

import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from pydantic import ValidationError

from src.dbmedic.deployment.contracts import (
    CatalogFingerprint,
    ChangeSpec,
    LookupProbe,
    OperatorApproval,
    RollbackApproval,
    SignedProvenance,
    VerificationArtifact,
    canonical_json,
    index_definition_digest,
    schema_fingerprint,
)
from src.dbmedic.deployment.policy import (
    validate_approval,
    validate_rollback_approval,
    validate_verification,
)

NOW = datetime(2026, 11, 30, 12, tzinfo=UTC)
TARGET = "pg-cluster-123/dbmedic"


def signed(model, key, key_id):
    signature = base64.b64encode(key.sign(model.signing_payload())).decode("ascii")
    return model.model_copy(update={
        "provenance": SignedProvenance(key_id=key_id, signature=signature),
    })


def change():
    fields = {
        "operation": "create_index",
        "template_version": "btree-index-v1",
        "schema_name": "public",
        "table_name": "olist_orders_dataset",
        "index_name": "idx_orders_customer",
        "columns": ("customer_id",),
        "method": "btree",
        "unique": False,
        "expected_schema_fingerprint": "a" * 64,
        "expected_index_absent": True,
    }
    draft = ChangeSpec.model_construct(**fields, tested_sql="placeholder")
    return ChangeSpec(**fields, tested_sql=draft.render_sql())


def artifact(key, key_id="verifier"):
    draft = VerificationArtifact.model_validate({
        "verification_id": "verify-123",
        "incident_id": "incident-123",
        "source_target_id": TARGET,
        "sandbox_snapshot_id": "snapshot-123",
        "completed_at": NOW - timedelta(minutes=5),
        "expires_at": NOW + timedelta(hours=1),
        "change": change(),
        "verification": {
            "outcome": "passed",
            "symptom_resolved": True,
            "integrity_passed": True,
            "regression_passed": True,
            "before": {"p95_latency_ms": 80, "sample_count": 100, "workload_id": "orders-by-customer-v1"},
            "after": {"p95_latency_ms": 12, "sample_count": 100, "workload_id": "orders-by-customer-v1"},
            "lookup_probe": {
                "query_template": "equality-lookup-v1", "column": "customer_id", "value": 42,
            },
            "evidence": [{
                "source": "workload", "source_id": "run-before-after",
                "observed_at": NOW.isoformat(), "summary": "Comparable workload measurements",
            }],
        },
        "provenance": {"key_id": key_id, "signature": base64.b64encode(bytes(64)).decode()},
    })
    return signed(draft, key, key_id)


def approval(plan, key, key_id="operator-1"):
    draft = OperatorApproval.model_validate({
        "deployment_id": plan.deployment_id,
        "target_id": plan.target_id,
        "verification_id": plan.verification_id,
        "change_digest": plan.change_digest,
        "operation": plan.operation,
        "policy_version": plan.policy_version,
        "issued_at": NOW.isoformat(),
        "expires_at": (NOW + timedelta(minutes=10)).isoformat(),
        "nonce": "a" * 32,
        "principal": "course-operator",
        "provenance": {"key_id": key_id, "signature": base64.b64encode(bytes(64)).decode()},
    })
    return signed(draft, key, key_id)


def test_registered_sql_is_derived_from_typed_identifiers():
    assert change().render_sql() == (
        'CREATE INDEX "idx_orders_customer" ON "public"."olist_orders_dataset" USING btree ("customer_id")'
    )


@pytest.mark.parametrize("sql", [
    'CREATE INDEX "idx_orders_customer" ON "public"."olist_orders_dataset" USING btree ("customer_id"); DROP TABLE customers',
    'CREATE UNIQUE INDEX "idx_orders_customer" ON "public"."olist_orders_dataset" USING btree ("customer_id")',
    'CREATE INDEX "idx_orders_customer" ON "public"."other_table" USING btree ("customer_id")',
])
def test_rejects_sql_that_differs_from_template(sql):
    with pytest.raises(ValidationError):
        ChangeSpec(
            operation="create_index", template_version="btree-index-v1", schema_name="public",
            table_name="olist_orders_dataset", index_name="idx_orders_customer",
            columns=("customer_id",), tested_sql=sql, expected_schema_fingerprint="a" * 64,
        )


def test_signature_covers_key_id_and_every_artifact_claim():
    verifier = Ed25519PrivateKey.generate()
    trusted = {"verifier": verifier.public_key()}
    value = artifact(verifier)
    value.verify_signature(trusted)
    expected_payload = value.model_dump(mode="json")
    expected_payload["provenance"].pop("signature")
    assert value.signing_payload() == canonical_json(expected_payload)

    changed_key_id = value.model_copy(update={
        "provenance": value.provenance.model_copy(update={"key_id": "other"}),
    })
    with pytest.raises(ValueError, match="signature"):
        changed_key_id.verify_signature({"verifier": verifier.public_key(), "other": verifier.public_key()})
    changed_target = value.model_copy(update={"source_target_id": "other/db"})
    with pytest.raises(ValueError, match="signature"):
        changed_target.verify_signature(trusted)


def test_policy_accepts_only_current_pass_for_configured_target():
    verifier = Ed25519PrivateKey.generate()
    value = artifact(verifier)
    plan = validate_verification(
        value, {"verifier": verifier.public_key()}, TARGET,
        {"public.olist_orders_dataset"},
        {"public.olist_orders_dataset": {"order_id", "customer_id"}},
        now=NOW,
    )
    assert plan.change_digest == value.change.digest
    assert plan.rendered_sql == value.change.render_sql()
    assert plan.expires_at == value.expires_at

    with pytest.raises(ValueError, match="target"):
        validate_verification(
            value, {"verifier": verifier.public_key()}, "other/db",
            {"public.olist_orders_dataset"},
            {"public.olist_orders_dataset": {"customer_id"}}, now=NOW,
        )
    with pytest.raises(ValueError, match="columns"):
        validate_verification(
            value, {"verifier": verifier.public_key()}, TARGET,
            {"public.olist_orders_dataset"},
            {"public.olist_orders_dataset": {"order_id"}}, now=NOW,
        )
    with pytest.raises(ValueError, match="not currently valid"):
        validate_verification(
            value, {"verifier": verifier.public_key()}, TARGET,
            {"public.olist_orders_dataset"},
            {"public.olist_orders_dataset": {"customer_id"}}, now=NOW + timedelta(hours=2),
        )
    failed = signed(value.model_copy(update={
        "verification": value.verification.model_copy(update={"outcome": "failed"}),
    }), verifier, "verifier")
    with pytest.raises(ValueError, match="only a passed"):
        validate_verification(
            failed, {"verifier": verifier.public_key()}, TARGET,
            {"public.olist_orders_dataset"},
            {"public.olist_orders_dataset": {"customer_id"}}, now=NOW,
        )
    missing_probe = signed(value.model_copy(update={
        "verification": value.verification.model_copy(update={"lookup_probe": None}),
    }), verifier, "verifier")
    with pytest.raises(ValueError, match="lookup probe"):
        validate_verification(
            missing_probe, {"verifier": verifier.public_key()}, TARGET,
            {"public.olist_orders_dataset"},
            {"public.olist_orders_dataset": {"customer_id"}}, now=NOW,
        )


def test_lookup_probe_is_typed_parameterized_and_uses_leading_index_column():
    probe = LookupProbe(column="customer_id", value=42)
    assert probe.render_sql(change()) == (
        'SELECT count(*) FROM "public"."olist_orders_dataset" WHERE "customer_id" = %s'
    )
    assert probe.parameters() == (42,)
    injected_value = '42); DROP TABLE customers; --'
    injection_probe = LookupProbe(column="customer_id", value=injected_value)
    assert injected_value not in injection_probe.render_sql(change())
    assert injection_probe.parameters() == (injected_value,)
    with pytest.raises(ValueError, match="indexed"):
        LookupProbe(column="order_id", value="not embedded").render_sql(change())
    with pytest.raises(ValidationError):
        LookupProbe(column="customer_id", value=True)


def test_schema_fingerprint_is_stable_across_catalog_row_order():
    common = {
        "schema_name": "public", "table_name": "orders", "relation_kind": "r",
        "columns": [
            {"attnum": 1, "name": "id", "type_name": "integer", "nullable": False,
             "identity": "", "generated": "", "default_expression": None, "collation": None},
            {"attnum": 2, "name": "customer_id", "type_name": "integer", "nullable": True,
             "identity": "", "generated": "", "default_expression": None, "collation": None},
        ],
        "indexes": [
            {"name": "orders_pkey", "definition": "CREATE UNIQUE INDEX orders_pkey ...",
             "valid": True, "unique": True, "method": "btree"},
        ],
        "constraints": [{"definition": "PRIMARY KEY (id)"}],
    }
    shuffled = common | {
        "columns": list(reversed(common["columns"])),
        "indexes": list(reversed(common["indexes"])),
        "constraints": list(reversed(common["constraints"])),
    }
    assert schema_fingerprint(common) == schema_fingerprint(CatalogFingerprint.model_validate(shuffled))
    assert schema_fingerprint(common) != schema_fingerprint(common | {"table_name": "other"})


def test_policy_rejects_probe_on_nonleading_index_column():
    verifier = Ed25519PrivateKey.generate()
    original = artifact(verifier)
    expanded_change = ChangeSpec(
        operation="create_index", template_version="btree-index-v1",
        schema_name="public", table_name="olist_orders_dataset",
        index_name="idx_orders_customer_order", columns=("customer_id", "order_id"),
        tested_sql=(
            'CREATE INDEX "idx_orders_customer_order" ON "public"."olist_orders_dataset" '
            'USING btree ("customer_id", "order_id")'
        ),
        expected_schema_fingerprint="a" * 64,
    )
    value = signed(original.model_copy(update={
        "change": expanded_change,
        "verification": original.verification.model_copy(update={
            "lookup_probe": LookupProbe(column="order_id", value=42),
        }),
    }), verifier, "verifier")
    with pytest.raises(ValueError, match="leading"):
        validate_verification(
            value, {"verifier": verifier.public_key()}, TARGET,
            {"public.olist_orders_dataset"},
            {"public.olist_orders_dataset": {"customer_id", "order_id"}}, now=NOW,
        )


def test_approval_signature_binds_operator_to_one_plan_and_expires():
    verifier = Ed25519PrivateKey.generate()
    operator = Ed25519PrivateKey.generate()
    plan = validate_verification(
        artifact(verifier), {"verifier": verifier.public_key()}, TARGET,
        {"public.olist_orders_dataset"},
        {"public.olist_orders_dataset": {"customer_id"}}, now=NOW,
    )
    signed_approval = approval(plan, operator)
    validate_approval(signed_approval, plan, {"operator-1": operator.public_key()}, now=NOW)

    other_plan = plan.model_copy(update={"target_id": "other-cluster/db"})
    with pytest.raises(ValueError, match="exact"):
        validate_approval(signed_approval, other_plan, {"operator-1": operator.public_key()}, now=NOW)
    with pytest.raises(ValueError, match="not currently valid"):
        validate_approval(
            signed_approval, plan, {"operator-1": operator.public_key()}, now=NOW + timedelta(minutes=11),
        )


def test_rollback_approval_binds_one_exact_index_identity():
    key = Ed25519PrivateKey.generate()
    definition = 'CREATE INDEX "idx_orders_customer" ON public.orders USING btree (customer_id)'
    draft = RollbackApproval.model_validate({
        "deployment_id": "3d38b6d3-68a8-48b9-8f16-96515b310b70",
        "target_id": TARGET, "index_oid": 24891, "index_schema": "public",
        "index_name": "idx_orders_customer",
        "index_definition_digest": index_definition_digest(definition),
        "issued_at": NOW.isoformat(), "expires_at": (NOW + timedelta(minutes=10)).isoformat(),
        "nonce": "b" * 32, "principal": "course-operator",
        "provenance": {"key_id": "operator-1", "signature": base64.b64encode(bytes(64)).decode()},
    })
    approval = signed(draft, key, "operator-1")
    validate_rollback_approval(
        approval, deployment_id=approval.deployment_id, target_id=TARGET, index_oid=24891,
        index_schema="public", index_name="idx_orders_customer",
        index_definition_digest=index_definition_digest(definition),
        trusted_keys={"operator-1": key.public_key()}, now=NOW,
    )
    with pytest.raises(ValueError, match="exact deployment index"):
        validate_rollback_approval(
            approval, deployment_id=approval.deployment_id, target_id=TARGET, index_oid=24892,
            index_schema="public", index_name="idx_orders_customer",
            index_definition_digest=index_definition_digest(definition),
            trusted_keys={"operator-1": key.public_key()}, now=NOW,
        )

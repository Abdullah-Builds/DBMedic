"""Fail-closed policy checks for verified changes and operator approvals."""

from __future__ import annotations

from collections.abc import Collection, Mapping
from datetime import UTC, datetime
from uuid import uuid4

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey
from psycopg import sql

from .contracts import (
    POLICY_VERSION,
    ROLLBACK_POLICY_VERSION,
    DeploymentPlan,
    OperatorApproval,
    RollbackApproval,
    VerificationArtifact,
)

LOCK_IMPACT = (
    "CREATE INDEX uses PostgreSQL's standard index build and can block writes "
    "while acquiring its table lock. The lock timeout is enforced during apply."
)


def validate_verification(
    artifact: VerificationArtifact,
    trusted_keys: Mapping[str, bytes | Ed25519PublicKey],
    configured_target_id: str,
    allowed_relations: Collection[str],
    allowed_columns: Mapping[str, Collection[str]],
    *,
    now: datetime | None = None,
    deployment_id: str | None = None,
) -> DeploymentPlan:
    """Validate a signed #8 result and bind it into a reviewable deployment plan."""
    current = (now or datetime.now(UTC)).astimezone(UTC)
    artifact.verify_signature(trusted_keys)
    if artifact.source_target_id != configured_target_id:
        raise ValueError("verification target does not match the configured main database")
    if artifact.verification.outcome != "passed":
        raise ValueError("only a passed sandbox verification can be deployed")
    if artifact.completed_at > current or artifact.expires_at <= current:
        raise ValueError("verification is not currently valid")

    change = artifact.change
    relation = change.schema_name + "." + change.table_name
    if relation not in allowed_relations:
        raise ValueError("relation is not approved for remediation")
    relation_columns = allowed_columns.get(relation)
    if relation_columns is None or not set(change.columns) <= set(relation_columns):
        raise ValueError("one or more index columns are not approved for this relation")
    probe = artifact.verification.lookup_probe
    if probe is None:
        raise ValueError("verification must include the registered lookup probe")
    if not change.columns or probe.column != change.columns[0]:
        raise ValueError("lookup probe must use the leading indexed column")
    probe.render_sql(change)

    identifier = str(uuid4()) if deployment_id is None else deployment_id
    rollback = sql.SQL("DROP INDEX {}.{}").format(
        sql.Identifier(change.schema_name), sql.Identifier(change.index_name)
    ).as_string()
    return DeploymentPlan(
        deployment_id=identifier,
        verification_id=artifact.verification_id,
        target_id=configured_target_id,
        change_digest=change.digest,
        operation=change.operation,
        policy_version=POLICY_VERSION,
        rendered_sql=change.render_sql(),
        change=change,
        expected_schema_fingerprint=change.expected_schema_fingerprint,
        created_at=current,
        expires_at=artifact.expires_at,
        lock_impact=LOCK_IMPACT,
        rollback_preview=rollback,
    )


def validate_approval(
    approval: OperatorApproval,
    plan: DeploymentPlan,
    trusted_keys: Mapping[str, bytes | Ed25519PublicKey],
    *,
    now: datetime | None = None,
) -> None:
    """Verify an operator signature and require an exact, current plan match."""
    current = (now or datetime.now(UTC)).astimezone(UTC)
    approval.verify_signature(trusted_keys)
    if approval.issued_at > current or approval.expires_at <= current:
        raise ValueError("operator approval is not currently valid")
    if approval.expires_at > plan.expires_at:
        raise ValueError("approval cannot outlive its verification or plan")
    expected = (
        approval.deployment_id == plan.deployment_id
        and approval.target_id == plan.target_id
        and approval.verification_id == plan.verification_id
        and approval.change_digest == plan.change_digest
        and approval.operation == plan.operation
        and approval.policy_version == plan.policy_version
    )
    if not expected:
        raise ValueError("approval does not authorize this exact deployment plan")


def validate_rollback_approval(
    approval: RollbackApproval,
    *,
    deployment_id: str,
    target_id: str,
    index_oid: int,
    index_schema: str,
    index_name: str,
    index_definition_digest: str,
    trusted_keys: Mapping[str, bytes | Ed25519PublicKey],
    now: datetime | None = None,
) -> None:
    """Validate separate authority for removing the exact deployed index.

    The caller must re-read and lock the catalog row immediately before DDL,
    then pass the index OID, qualified name, and digest of the exact definition
    captured from that row. The one-time nonce still needs atomic consumption
    by the store.
    """
    current = (now or datetime.now(UTC)).astimezone(UTC)
    approval.verify_signature(trusted_keys)
    if approval.issued_at > current or approval.expires_at <= current:
        raise ValueError("rollback approval is not currently valid")
    expected = (
        approval.deployment_id == deployment_id
        and approval.target_id == target_id
        and approval.index_oid == index_oid
        and approval.index_schema == index_schema
        and approval.index_name == index_name
        and approval.index_definition_digest == index_definition_digest
        and approval.policy_version == ROLLBACK_POLICY_VERSION
    )
    if not expected:
        raise ValueError("rollback approval does not authorize this exact deployment index")

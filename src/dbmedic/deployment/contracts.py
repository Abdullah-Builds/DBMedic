"""Signed, versioned handoff contracts for deployment authorization."""

from __future__ import annotations

import base64
import binascii
import hashlib
import json
from collections.abc import Mapping
from datetime import UTC, datetime
from typing import Annotated, Literal

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey
from psycopg import sql
from pydantic import (
    AwareDatetime,
    Field,
    StrictInt,
    StringConstraints,
    field_validator,
    model_validator,
)

from ..agents.schemas import Contract

Identifier = Annotated[str, StringConstraints(min_length=1, max_length=63, pattern=r"^[A-Za-z_][A-Za-z0-9_$]*$")]
Digest = Annotated[str, StringConstraints(pattern=r"^[0-9a-f]{64}$")]
DeploymentId = Annotated[
    str,
    StringConstraints(
        pattern=r"^[0-9a-f]{8}-[0-9a-f]{4}-[1-8][0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$"
    ),
]
ProbeText = Annotated[str, StringConstraints(strict=True, max_length=256)]
ARTIFACT_VERSION = "dbmedic.verification.v1"
POLICY_VERSION = "deployment-policy-v1"
ROLLBACK_POLICY_VERSION = "rollback-policy-v1"


def canonical_json(value: object) -> bytes:
    """Serialize data deterministically for signatures and digests."""
    return json.dumps(value, ensure_ascii=False, allow_nan=False, sort_keys=True, separators=(",", ":")).encode("utf-8")


def index_definition_digest(definition: str) -> str:
    """Return the SHA-256 of the exact PostgreSQL index definition text."""
    return hashlib.sha256(definition.encode("utf-8")).hexdigest()


class SignedProvenance(Contract):
    algorithm: Literal["Ed25519"] = "Ed25519"
    key_id: Annotated[str, StringConstraints(min_length=1, max_length=128, pattern=r"^[^\s]+$")]
    signature: Annotated[str, StringConstraints(min_length=88, max_length=88, pattern=r"^[A-Za-z0-9+/]{86}==$")]

    @field_validator("signature")
    @classmethod
    def validate_base64(cls, value: str) -> str:
        try:
            decoded = base64.b64decode(value, validate=True)
        except (binascii.Error, ValueError) as exc:
            raise ValueError("signature must be valid base64") from exc
        if len(decoded) != 64:
            raise ValueError("Ed25519 signatures must contain 64 bytes")
        if base64.b64encode(decoded).decode("ascii") != value:
            raise ValueError("signature must use canonical base64")
        return value

    def bytes(self) -> bytes:
        return base64.b64decode(self.signature, validate=True)


def verify_signed_payload(provenance: SignedProvenance, payload: bytes, trusted_keys: Mapping[str, bytes | Ed25519PublicKey], message: str) -> None:
    key = trusted_keys.get(provenance.key_id)
    if key is None:
        raise ValueError("signer is not trusted")
    try:
        public_key = Ed25519PublicKey.from_public_bytes(key) if isinstance(key, bytes) else key
        public_key.verify(provenance.bytes(), payload)
    except (InvalidSignature, ValueError) as exc:
        raise ValueError(message) from exc


class ChangeSpec(Contract):
    """The only deployable operation in v1 is a plain B-tree index."""
    operation: Literal["create_index"]
    template_version: Literal["btree-index-v1"]
    schema_name: Identifier
    table_name: Identifier
    index_name: Identifier
    columns: tuple[Identifier, ...] = Field(min_length=1, max_length=8)
    method: Literal["btree"] = "btree"
    unique: Literal[False] = False
    tested_sql: Annotated[str, StringConstraints(min_length=1, max_length=2048)]
    expected_schema_fingerprint: Digest
    expected_index_absent: Literal[True] = True

    @field_validator("columns")
    @classmethod
    def unique_columns(cls, value: tuple[str, ...]) -> tuple[str, ...]:
        if len(set(value)) != len(value):
            raise ValueError("index columns must be unique")
        return value

    def render_sql(self) -> str:
        columns = sql.SQL(", ").join(sql.Identifier(column) for column in self.columns)
        return sql.SQL("CREATE INDEX {} ON {} USING btree ({})").format(
            sql.Identifier(self.index_name),
            sql.Identifier(self.schema_name, self.table_name),
            columns,
        ).as_string()

    @property
    def digest(self) -> str:
        return hashlib.sha256(canonical_json({
            "operation": self.operation, "template_version": self.template_version,
            "schema_name": self.schema_name, "table_name": self.table_name,
            "index_name": self.index_name, "columns": self.columns,
            "method": self.method, "unique": self.unique, "tested_sql": self.tested_sql,
            "expected_schema_fingerprint": self.expected_schema_fingerprint,
        })).hexdigest()

    @model_validator(mode="after")
    def match_registered_template(self) -> ChangeSpec:
        if self.tested_sql != self.render_sql():
            raise ValueError("tested SQL must exactly match registered B-tree template")
        return self


class CatalogColumn(Contract):
    """One ordered column row used for deterministic schema drift checks."""

    attnum: int = Field(ge=1)
    name: Identifier
    type_name: Annotated[str, StringConstraints(min_length=1, max_length=256)]
    nullable: bool
    default_expression: Annotated[str, StringConstraints(max_length=2048)] | None = None
    identity: Annotated[str, StringConstraints(max_length=1)] = ""
    generated: Annotated[str, StringConstraints(max_length=1)] = ""
    collation: Annotated[str, StringConstraints(max_length=256)] | None = None


class CatalogIndex(Contract):
    name: Identifier
    definition: Annotated[str, StringConstraints(min_length=1, max_length=4096)]
    valid: bool
    unique: bool
    method: Annotated[str, StringConstraints(min_length=1, max_length=32)]


class CatalogConstraint(Contract):
    definition: Annotated[str, StringConstraints(min_length=1, max_length=4096)]


class CatalogFingerprint(Contract):
    """Stable, explicit subset of PostgreSQL catalog state for one relation."""

    schema_name: Identifier
    table_name: Identifier
    relation_kind: Literal["r", "p"]
    columns: tuple[CatalogColumn, ...]
    indexes: tuple[CatalogIndex, ...]
    constraints: tuple[CatalogConstraint, ...]

    @model_validator(mode="after")
    def unique_catalog_names(self) -> CatalogFingerprint:
        if len({column.name for column in self.columns}) != len(self.columns):
            raise ValueError("catalog columns must have unique names")
        if len({index.name for index in self.indexes}) != len(self.indexes):
            raise ValueError("catalog indexes must have unique names")
        return self


def schema_fingerprint(snapshot: CatalogFingerprint | Mapping[str, object]) -> str:
    """Hash a canonical catalog snapshot shared by verifier and controller.

    Columns are ordered by PostgreSQL ``attnum``; indexes and constraints are
    ordered by stable content so the result does not depend on query row order.
    """
    catalog = snapshot if isinstance(snapshot, CatalogFingerprint) else CatalogFingerprint.model_validate(snapshot)
    normalized = catalog.model_copy(update={
        "columns": tuple(sorted(catalog.columns, key=lambda column: column.attnum)),
        "indexes": tuple(sorted(catalog.indexes, key=lambda index: index.name)),
        "constraints": tuple(sorted(catalog.constraints, key=lambda constraint: constraint.definition)),
    })
    return hashlib.sha256(canonical_json(normalized.model_dump(mode="json"))).hexdigest()


class LookupProbe(Contract):
    """Registered equality lookup. Values are always bound, never SQL text."""

    query_template: Literal["equality-lookup-v1"] = "equality-lookup-v1"
    column: Identifier
    value: StrictInt | ProbeText

    def render_sql(self, change: ChangeSpec) -> str:
        if self.column not in change.columns:
            raise ValueError("lookup probe column must be indexed by the verified change")
        return sql.SQL("SELECT count(*) FROM {} WHERE {} = %s").format(
            sql.Identifier(change.schema_name, change.table_name),
            sql.Identifier(self.column),
        ).as_string()

    def parameters(self) -> tuple[int | str]:
        return (self.value,)


class Evidence(Contract):
    source: Literal["elasticsearch", "postgresql", "workload"]
    source_id: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=256)]
    observed_at: AwareDatetime
    summary: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=1000)]


class Performance(Contract):
    p95_latency_ms: float = Field(ge=0, allow_inf_nan=False)
    sample_count: int = Field(ge=1)
    workload_id: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=256)]


class VerificationResult(Contract):
    outcome: Literal["passed", "failed"]
    symptom_resolved: bool
    integrity_passed: bool
    regression_passed: bool
    before: Performance
    after: Performance
    lookup_probe: LookupProbe | None = None
    evidence: tuple[Evidence, ...] = Field(min_length=1, max_length=50)

    @model_validator(mode="after")
    def consistent_pass(self) -> VerificationResult:
        if self.outcome == "passed" and not (self.symptom_resolved and self.integrity_passed and self.regression_passed):
            raise ValueError("passed verification requires all required checks")
        if self.before.workload_id != self.after.workload_id:
            raise ValueError("performance comparison must use the same workload")
        if self.outcome == "passed":
            if self.lookup_probe is None:
                raise ValueError("passed verification requires the registered lookup probe")
            if (
                self.before.sample_count < 20
                or self.after.sample_count < 20
                or self.before.sample_count != self.after.sample_count
            ):
                raise ValueError("passed verification requires at least 20 comparable samples")
        return self


class VerificationArtifact(Contract):
    artifact_version: Literal["dbmedic.verification.v1"] = ARTIFACT_VERSION
    verification_id: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=128)]
    incident_id: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=256)]
    source_target_id: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=128)]
    sandbox_snapshot_id: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=128)]
    completed_at: AwareDatetime
    expires_at: AwareDatetime
    change: ChangeSpec
    verification: VerificationResult
    provenance: SignedProvenance

    @field_validator("completed_at", "expires_at")
    @classmethod
    def normalize_utc(cls, value: datetime) -> datetime:
        return value.astimezone(UTC)

    @model_validator(mode="after")
    def expiry_follows_completion(self) -> VerificationArtifact:
        if self.expires_at <= self.completed_at:
            raise ValueError("expiry must follow verification completion")
        return self

    def signing_payload(self) -> bytes:
        payload = self.model_dump(mode="json")
        payload["provenance"].pop("signature")
        return canonical_json(payload)

    def verify_signature(self, trusted_keys: Mapping[str, bytes | Ed25519PublicKey]) -> None:
        verify_signed_payload(self.provenance, self.signing_payload(), trusted_keys, "verification signature is invalid")


class OperatorApproval(Contract):
    approval_version: Literal["dbmedic.approval.v1"] = "dbmedic.approval.v1"
    deployment_id: DeploymentId
    target_id: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=128)]
    verification_id: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=128)]
    change_digest: Digest
    operation: Literal["create_index"]
    policy_version: Literal["deployment-policy-v1"] = POLICY_VERSION
    issued_at: AwareDatetime
    expires_at: AwareDatetime
    nonce: Annotated[str, StringConstraints(pattern=r"^[0-9a-f]{32}$")]
    principal: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=128)]
    provenance: SignedProvenance

    @field_validator("issued_at", "expires_at")
    @classmethod
    def normalize_utc(cls, value: datetime) -> datetime:
        return value.astimezone(UTC)

    @model_validator(mode="after")
    def valid_window(self) -> OperatorApproval:
        if self.expires_at <= self.issued_at:
            raise ValueError("approval expiry must follow issue time")
        return self

    def signing_payload(self) -> bytes:
        payload = self.model_dump(mode="json")
        payload["provenance"].pop("signature")
        return canonical_json(payload)

    def verify_signature(self, trusted_keys: Mapping[str, bytes | Ed25519PublicKey]) -> None:
        verify_signed_payload(self.provenance, self.signing_payload(), trusted_keys, "approval signature is invalid")


class RollbackApproval(Contract):
    """Separate signed authority to compensate one exact created index."""

    approval_version: Literal["dbmedic.rollback-approval.v1"] = "dbmedic.rollback-approval.v1"
    deployment_id: DeploymentId
    target_id: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=128)]
    index_oid: int = Field(gt=0, le=4_294_967_295)
    index_schema: Identifier
    index_name: Identifier
    index_definition_digest: Digest
    policy_version: Literal["rollback-policy-v1"] = ROLLBACK_POLICY_VERSION
    issued_at: AwareDatetime
    expires_at: AwareDatetime
    nonce: Annotated[str, StringConstraints(pattern=r"^[0-9a-f]{32}$")]
    principal: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=128)]
    provenance: SignedProvenance

    @field_validator("issued_at", "expires_at")
    @classmethod
    def normalize_utc(cls, value: datetime) -> datetime:
        return value.astimezone(UTC)

    @model_validator(mode="after")
    def valid_window(self) -> RollbackApproval:
        if self.expires_at <= self.issued_at:
            raise ValueError("rollback approval expiry must follow issue time")
        return self

    def signing_payload(self) -> bytes:
        payload = self.model_dump(mode="json")
        payload["provenance"].pop("signature")
        return canonical_json(payload)

    def verify_signature(self, trusted_keys: Mapping[str, bytes | Ed25519PublicKey]) -> None:
        verify_signed_payload(self.provenance, self.signing_payload(), trusted_keys, "rollback approval signature is invalid")


class DeploymentPlan(Contract):
    deployment_id: DeploymentId
    verification_id: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=128)]
    target_id: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=128)]
    change_digest: Digest
    operation: Literal["create_index"]
    policy_version: Literal["deployment-policy-v1"] = POLICY_VERSION
    rendered_sql: Annotated[str, StringConstraints(min_length=1, max_length=2048)]
    change: ChangeSpec
    expected_schema_fingerprint: Digest
    created_at: AwareDatetime
    expires_at: AwareDatetime
    lock_impact: Annotated[str, StringConstraints(min_length=1, max_length=500)]
    rollback_preview: Annotated[str, StringConstraints(min_length=1, max_length=2048)]

    @model_validator(mode="after")
    def plan_matches_change(self) -> DeploymentPlan:
        if self.change_digest != self.change.digest or self.rendered_sql != self.change.render_sql():
            raise ValueError("plan does not match its typed change")
        if self.expected_schema_fingerprint != self.change.expected_schema_fingerprint:
            raise ValueError("plan schema fingerprint differs from verified change")
        if self.expires_at <= self.created_at:
            raise ValueError("plan expiry must follow creation")
        return self

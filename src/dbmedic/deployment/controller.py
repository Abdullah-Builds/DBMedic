"""Fail-closed controller for deploying sandbox-verified PostgreSQL indexes."""

from __future__ import annotations

import logging
import math
import re
from collections.abc import Collection, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from uuid import UUID

import psycopg
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey
from psycopg import sql
from psycopg.rows import dict_row

from . import policy
from .contracts import (
    ROLLBACK_POLICY_VERSION,
    CatalogFingerprint,
    DeploymentPlan,
    OperatorApproval,
    RollbackApproval,
    VerificationArtifact,
    index_definition_digest,
)
from .contracts import schema_fingerprint as canonical_schema_fingerprint
from .store import DeploymentStore

logger = logging.getLogger(__name__)
_SAFE_ARTIFACT_ID = re.compile(r"^[A-Za-z0-9_.-]{1,128}$")
_IDENTIFIER = re.compile(r"^[A-Za-z_][A-Za-z0-9_$]{0,62}$")


class DeploymentSafetyError(RuntimeError):
    """The live target or catalog did not meet the approved plan's preconditions."""


class ArtifactRegistry:
    """Read-only registry of immutable signed verification artifacts."""

    def __init__(self, directory: Path | str) -> None:
        self.directory = Path(directory).resolve()

    def get(self, verification_id: str) -> VerificationArtifact:
        if not _SAFE_ARTIFACT_ID.fullmatch(verification_id):
            raise ValueError("Invalid verification ID")
        path = (self.directory / f"{verification_id}.json").resolve()
        if path.parent != self.directory or not path.is_file():
            raise FileNotFoundError("Verification artifact was not found")
        if path.stat().st_size > 128 * 1024:
            raise ValueError("Verification artifact exceeds the configured size limit")
        return VerificationArtifact.model_validate_json(path.read_bytes())


@dataclass(frozen=True)
class ControllerConfig:
    """Explicit identity, privilege and resource limits for the writer process."""

    dsn: str
    database: str
    target_id: str
    system_identifier: str
    allowed_relations: Mapping[str, Collection[str]]
    trusted_verifier_keys: Mapping[str, bytes | Ed25519PublicKey]
    trusted_operator_keys: Mapping[str, bytes | Ed25519PublicKey]
    trusted_operator_principals: Mapping[str, str] | None = None
    owner_role: str = "dbmedic_managed_owner"
    writer_role: str = "dbmedic_controller"
    journal_schema: str = "dbmedic_deployment"
    max_relation_bytes: int = 1_073_741_824
    lock_timeout_ms: int = 3_000
    statement_timeout_ms: int = 60_000

    def __post_init__(self) -> None:
        if not self.dsn or not self.database or not self.system_identifier:
            raise ValueError("Database DSN, database and system identifier are required")
        if self.target_id != f"{self.system_identifier}/{self.database}":
            raise ValueError("target_id must be '<system_identifier>/<database>'")
        for role in (self.owner_role, self.writer_role, self.journal_schema):
            if not _IDENTIFIER.fullmatch(role):
                raise ValueError("Invalid managed role or journal schema identifier")
        if self.max_relation_bytes <= 0:
            raise ValueError("Relation size limit must be positive")
        if not 1 <= self.lock_timeout_ms <= 60_000:
            raise ValueError("Lock timeout must be between 1 and 60000 milliseconds")
        if not 1 <= self.statement_timeout_ms <= 600_000:
            raise ValueError("Statement timeout must be between 1 and 600000 milliseconds")
        if not self.allowed_relations:
            raise ValueError("At least one managed relation must be configured")
        for relation, columns in self.allowed_relations.items():
            parts = relation.split(".")
            if len(parts) != 2 or not all(_IDENTIFIER.fullmatch(part) for part in parts):
                raise ValueError("Allowed relations must use simple schema.table identifiers")
            if not columns or not all(_IDENTIFIER.fullmatch(column) for column in columns):
                raise ValueError("Allowed columns must be non-empty valid identifiers")


def _fingerprint_facts(conn: psycopg.Connection, schema_name: str, table_name: str) -> CatalogFingerprint:
    """Return portable catalog facts; intentionally omit OIDs, owner and statistics."""
    row = conn.execute(
        """
        SELECT c.relkind,
               COALESCE((
                   SELECT jsonb_agg(jsonb_build_object(
                       'attnum', a.attnum,
                       'name', a.attname,
                       'type_name', format_type(a.atttypid, a.atttypmod),
                       'nullable', NOT a.attnotnull,
                       'default_expression', pg_get_expr(d.adbin, d.adrelid, true),
                       'identity', a.attidentity,
                       'generated', a.attgenerated,
                       'collation', CASE WHEN coll.oid IS NULL THEN NULL
                           ELSE cn.nspname || '.' || coll.collname END
                   ) ORDER BY a.attnum)
                   FROM pg_attribute a
                   LEFT JOIN pg_attrdef d ON d.adrelid = a.attrelid AND d.adnum = a.attnum
                   LEFT JOIN pg_collation coll ON coll.oid = a.attcollation
                   LEFT JOIN pg_namespace cn ON cn.oid = coll.collnamespace
                   WHERE a.attrelid = c.oid AND a.attnum > 0 AND NOT a.attisdropped
               ), '[]'::jsonb) AS columns,
               COALESCE((
                   SELECT jsonb_agg(jsonb_build_object(
                       'name', ix.relname,
                       'definition', pg_get_indexdef(i.indexrelid),
                       'valid', i.indisvalid,
                       'unique', i.indisunique,
                       'method', am.amname
                   ) ORDER BY ins.nspname, ix.relname)
                   FROM pg_index i
                   JOIN pg_class ix ON ix.oid = i.indexrelid
                   JOIN pg_namespace ins ON ins.oid = ix.relnamespace
                   JOIN pg_am am ON am.oid = ix.relam
                   WHERE i.indrelid = c.oid
               ), '[]'::jsonb) AS indexes,
               COALESCE((
                   SELECT jsonb_agg(jsonb_build_object(
                       'definition', pg_get_constraintdef(con.oid, true)
                   ) ORDER BY con.contype, pg_get_constraintdef(con.oid, true))
                   FROM pg_constraint con WHERE con.conrelid = c.oid
               ), '[]'::jsonb) AS constraints
        FROM pg_class c
        JOIN pg_namespace n ON n.oid = c.relnamespace
        WHERE n.nspname = %s AND c.relname = %s
        """,
        (schema_name, table_name),
    ).fetchone()
    if row is None:
        raise DeploymentSafetyError("Managed relation does not exist")
    return CatalogFingerprint.model_validate({
        "schema_name": schema_name,
        "table_name": table_name,
        "relation_kind": row["relkind"],
        "columns": row["columns"],
        "indexes": row["indexes"],
        "constraints": row["constraints"],
    })


def schema_fingerprint(conn: psycopg.Connection, schema_name: str, table_name: str) -> str:
    """Hash the approved portable table-catalog representation."""
    return canonical_schema_fingerprint(_fingerprint_facts(conn, schema_name, table_name))


class DeploymentController:
    """Validate, authorize, execute, and audit the registered index operation."""

    def __init__(self, config: ControllerConfig, registry: ArtifactRegistry,
                 store: DeploymentStore | None = None) -> None:
        self.config = config
        self.registry = registry
        self.store = store or DeploymentStore(config.dsn, config.journal_schema)
        if self.store.schema != config.journal_schema:
            raise ValueError("Deployment store schema differs from controller configuration")
        self.store.bind_target_identity(
            database=config.database,
            system_identifier=config.system_identifier,
            writer_role=config.writer_role,
        )

    def _connect(self) -> psycopg.Connection:
        return psycopg.connect(
            self.config.dsn,
            connect_timeout=5,
            options=(f"-c statement_timeout={self.config.statement_timeout_ms} "
                     f"-c lock_timeout={self.config.lock_timeout_ms}"),
            row_factory=dict_row,
        )

    def _verify_target(self, conn: psycopg.Connection) -> None:
        try:
            actual = conn.execute(
                "SELECT current_database() AS database, current_user AS role, "
                "system_identifier::text AS system_identifier "
                "FROM pg_control_system()"
            ).fetchone()
        except psycopg.Error as exc:
            raise DeploymentSafetyError("Unable to verify PostgreSQL cluster identity") from exc
        if (actual["database"] != self.config.database
                or actual["role"] != self.config.writer_role
                or actual["system_identifier"] != self.config.system_identifier
                or self.config.target_id != f"{actual['system_identifier']}/{actual['database']}"):
            raise DeploymentSafetyError("Connected PostgreSQL target does not match configured identity")

    def initialize(self) -> None:
        """Initialize the controller-owned journal only after target verification."""
        with self._connect() as conn:
            self._verify_target(conn)
        self.store.initialize()

    def fingerprint(self, schema_name: str, table_name: str) -> str:
        self._validate_identifier(schema_name)
        self._validate_identifier(table_name)
        with self._connect() as conn:
            self._verify_target(conn)
            return schema_fingerprint(conn, schema_name, table_name)

    @staticmethod
    def _validate_identifier(value: str) -> None:
        if not _IDENTIFIER.fullmatch(value):
            raise ValueError("Invalid PostgreSQL identifier")

    def _relation_key(self, change) -> str:
        return f"{change.schema_name}.{change.table_name}"

    def _verify_allowed_change(self, plan: DeploymentPlan) -> None:
        relation = self._relation_key(plan.change)
        allowed_columns = self.config.allowed_relations.get(relation)
        if allowed_columns is None or not set(plan.change.columns) <= set(allowed_columns):
            raise DeploymentSafetyError("Verified change is outside the configured relation/column allowlist")

    def _verify_principal(self, provenance, principal: str) -> None:
        key_id = provenance.key_id
        expected = (self.config.trusted_operator_principals or {}).get(key_id, key_id)
        if principal != expected:
            raise ValueError("Signed principal does not match the trusted operator credential")

    def _verify_relation(self, conn: psycopg.Connection, plan: DeploymentPlan, *, lock: bool) -> dict[str, Any]:
        change = plan.change
        relation = sql.Identifier(change.schema_name, change.table_name)
        self._verify_allowed_change(plan)
        if lock:
            conn.execute(sql.SQL("LOCK TABLE {} IN SHARE MODE").format(relation))
        row = conn.execute(
            """
            SELECT c.oid, c.relkind, pg_get_userbyid(c.relowner) AS owner,
                   pg_total_relation_size(c.oid) AS bytes
            FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
            WHERE n.nspname = %s AND c.relname = %s
            """,
            (change.schema_name, change.table_name),
        ).fetchone()
        if row is None or row["relkind"] != "r":
            raise DeploymentSafetyError("Only an existing ordinary table can receive the registered index")
        if row["owner"] != self.config.owner_role:
            raise DeploymentSafetyError("Managed table is not owned by the configured deployment owner")
        if row["bytes"] > self.config.max_relation_bytes:
            raise DeploymentSafetyError("Managed relation exceeds the configured size limit")
        columns = conn.execute(
            """SELECT attname FROM pg_attribute
               WHERE attrelid = %s AND attnum > 0 AND NOT attisdropped""",
            (row["oid"],),
        ).fetchall()
        present_columns = {item["attname"] for item in columns}
        if not set(change.columns) <= present_columns:
            raise DeploymentSafetyError("One or more verified index columns no longer exist")
        if schema_fingerprint(conn, change.schema_name, change.table_name) != plan.expected_schema_fingerprint:
            raise DeploymentSafetyError("Main table catalog differs from the verified schema fingerprint")
        existing = conn.execute(
            """SELECT c.oid FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
               WHERE n.nspname = %s AND c.relname = %s""",
            (change.schema_name, change.index_name),
        ).fetchone()
        if existing is not None:
            raise DeploymentSafetyError("The planned index name already exists")
        return row

    def prepare(self, verification_id: str) -> DeploymentPlan:
        """Validate signed sandbox evidence and persist a reviewable exact plan."""
        artifact = self.registry.get(verification_id)
        plan = policy.validate_verification(
            artifact, self.config.trusted_verifier_keys, self.config.target_id,
            tuple(self.config.allowed_relations), self.config.allowed_relations,
        )
        self._verify_allowed_change(plan)
        with self._connect() as conn:
            self._verify_target(conn)
            self._verify_relation(conn, plan, lock=False)
        row = self.store.create_plan(plan)
        return DeploymentPlan.model_validate(row["plan"])

    def approve(self, approval: OperatorApproval) -> dict[str, Any]:
        """Verify a signed approval for exactly one persisted plan."""
        try:
            record = self.store.get(approval.deployment_id)
            plan = DeploymentPlan.model_validate(record["plan"])
            policy.validate_approval(approval, plan, self.config.trusted_operator_keys)
            self._verify_principal(approval.provenance, approval.principal)
            if record["state"] != "prepared":
                raise ValueError("Deployment is not awaiting approval")
            if record["baseline"] is None:
                raise ValueError("A registered workload baseline is required before approval")
            return self.store.save_approval(approval.deployment_id, approval)
        except (KeyError, ValueError) as exc:
            self._best_effort_audit(approval.deployment_id, "approval_rejected", {
                "reason": str(exc)[:300],
                "principal": approval.principal,
            }, approval.principal)
            raise

    def _best_effort_audit(self, deployment_id: str, event_type: str,
                           details: dict[str, Any], principal: str | None = None) -> None:
        try:
            self.store.audit(deployment_id, event_type, principal=principal, details=details)
        except Exception:  # An audit outage must not mask the primary failure.
            logger.exception("Could not persist %s audit event", event_type)

    def _revalidate(self, record: dict[str, Any]) -> tuple[DeploymentPlan, VerificationArtifact, OperatorApproval]:
        plan = DeploymentPlan.model_validate(record["plan"])
        artifact = self.registry.get(plan.verification_id)
        refreshed = policy.validate_verification(
            artifact,
            self.config.trusted_verifier_keys,
            self.config.target_id,
            tuple(self.config.allowed_relations),
            self.config.allowed_relations,
            deployment_id=plan.deployment_id,
        )
        if (refreshed.verification_id != plan.verification_id
                or refreshed.target_id != plan.target_id
                or refreshed.change_digest != plan.change_digest
                or refreshed.rendered_sql != plan.rendered_sql
                or refreshed.expires_at != plan.expires_at):
            raise DeploymentSafetyError("Signed verification is expired or no longer matches the approved plan")
        approval = OperatorApproval.model_validate(record["approval"])
        policy.validate_approval(approval, plan, self.config.trusted_operator_keys)
        self._verify_principal(approval.provenance, approval.principal)
        return plan, artifact, approval

    def _read_index(self, conn: psycopg.Connection, index_oid: int) -> dict[str, Any] | None:
        row = conn.execute(
            """
            SELECT i.indexrelid::bigint AS index_oid,
                   ins.nspname AS index_schema, ix.relname AS index_name,
                   tn.nspname AS table_schema, tbl.relname AS table_name,
                   am.amname AS method, i.indisunique AS unique,
                   i.indisvalid AS valid, i.indisready AS ready,
                   i.indnkeyatts AS key_attribute_count,
                   pg_get_indexdef(i.indexrelid) AS definition,
                   ARRAY(
                       SELECT a.attname
                       FROM unnest(i.indkey) WITH ORDINALITY AS k(attnum, ord)
                       JOIN pg_attribute a ON a.attrelid = i.indrelid AND a.attnum = k.attnum
                       WHERE k.ord <= i.indnkeyatts ORDER BY k.ord
                   ) AS columns,
                   EXISTS (SELECT 1 FROM pg_constraint con WHERE con.conindid = i.indexrelid) AS constraint_owned
            FROM pg_index i
            JOIN pg_class ix ON ix.oid = i.indexrelid
            JOIN pg_namespace ins ON ins.oid = ix.relnamespace
            JOIN pg_class tbl ON tbl.oid = i.indrelid
            JOIN pg_namespace tn ON tn.oid = tbl.relnamespace
            JOIN pg_am am ON am.oid = ix.relam
            WHERE i.indexrelid = %s
            """,
            (index_oid,),
        ).fetchone()
        return row

    def _receipt_matches(self, conn: psycopg.Connection, receipt: Mapping[str, Any]) -> bool:
        current = self._read_index(conn, int(receipt["index_oid"]))
        return bool(
            current
            and current["valid"] and current["ready"]
            and not current["constraint_owned"]
            and current["index_oid"] == int(receipt["index_oid"])
            and current["index_schema"] == receipt["index_schema"]
            and current["index_name"] == receipt["index_name"]
            and current["table_schema"] == receipt["table_schema"]
            and current["table_name"] == receipt["table_name"]
            and current["method"] == receipt["method"] == "btree"
            and current["unique"] is False
            and list(current["columns"]) == list(receipt["columns"])
            and current["definition"] == receipt["definition"]
        )

    def _receipt_matches_plan(self, deployment_id: str, record: Mapping[str, Any]) -> bool:
        receipt = record["receipt"]
        if not receipt:
            return False
        plan = DeploymentPlan.model_validate(record["plan"])
        change = plan.change
        return bool(
            receipt["deployment_id"] == deployment_id
            and receipt["target_id"] == self.config.target_id
            and receipt["database"] == self.config.database
            and receipt["system_identifier"] == self.config.system_identifier
            and receipt["change_digest"] == plan.change_digest
            and receipt["index_schema"] == change.schema_name
            and receipt["index_name"] == change.index_name
            and receipt["table_schema"] == change.schema_name
            and receipt["table_name"] == change.table_name
            and list(receipt["columns"]) == list(change.columns)
            and receipt["method"] == change.method
            and receipt["unique"] == change.unique
        )

    def assert_receipt_index(self, deployment_id: str) -> bool:
        """Check that the exact committed index still exists and matches its receipt."""
        record = self.store.get(deployment_id)
        receipt = record["receipt"]
        if (not receipt or record["state"] == "rolled_back"
                or not self._receipt_matches_plan(deployment_id, record)):
            raise DeploymentSafetyError("Deployment has no active committed index receipt")
        with self._connect() as conn:
            self._verify_target(conn)
            if not self._receipt_matches(conn, receipt):
                raise DeploymentSafetyError("Committed index identity or definition no longer matches receipt")
        return True

    def apply(self, deployment_id: str) -> dict[str, Any]:
        """Apply a single approved index and atomically persist its receipt and nonce use."""
        record = self.store.get(deployment_id)
        if record["receipt"] is not None:
            return record["receipt"]
        if record["state"] not in {"approved", "applying"}:
            raise ValueError("Deployment requires a valid operator approval before apply")
        plan, _artifact, approval = self._revalidate(record)
        self._verify_allowed_change(plan)
        if record["state"] == "approved":
            with self.store.connect() as journal:
                journal.execute(
                    sql.SQL("UPDATE {} SET state = 'applying', updated_at = now() WHERE deployment_id = %s AND state = 'approved'").format(
                        self.store.table("deployments")), (UUID(deployment_id),),
                )
                self.store.event(journal, deployment_id, "apply_started", principal=approval.principal,
                                 details={"change_digest": plan.change_digest})
        try:
            with self._connect() as conn:
                self._verify_target(conn)
                conn.execute("SELECT pg_advisory_xact_lock(hashtext(%s), hashtext(%s))",
                             (self.config.target_id, self._relation_key(plan.change)))
                conn.execute("SELECT set_config('lock_timeout', %s, true)",
                             (f"{self.config.lock_timeout_ms}ms",))
                conn.execute("SELECT set_config('statement_timeout', %s, true)",
                             (f"{self.config.statement_timeout_ms}ms",))
                current = conn.execute(
                    sql.SQL("SELECT state, approval_nonce, receipt FROM {} "
                            "WHERE deployment_id = %s FOR UPDATE").format(
                                self.store.table("deployments")),
                    (UUID(deployment_id),),
                ).fetchone()
                if current is None:
                    raise KeyError("Deployment not found")
                if current["receipt"] is not None:
                    return current["receipt"]
                if current["state"] != "applying" or current["approval_nonce"] != approval.nonce:
                    raise DeploymentSafetyError("Persisted approval state changed before apply")
                nonce = conn.execute(
                    sql.SQL("""SELECT consumed_at, expires_at, deployment_id, principal
                        FROM {} WHERE nonce = %s FOR UPDATE""").format(self.store.table("approval_nonces")),
                    (approval.nonce,),
                ).fetchone()
                if (nonce is None or nonce["consumed_at"] is not None
                        or nonce["deployment_id"] != UUID(deployment_id)
                        or nonce["principal"] != approval.principal
                        or nonce["expires_at"] <= datetime.now(UTC)):
                    raise DeploymentSafetyError("Approval nonce is missing, expired, or already consumed")
                conn.execute(sql.SQL("SET LOCAL ROLE {}").format(sql.Identifier(self.config.owner_role)))
                self._verify_relation(conn, plan, lock=True)
                conn.execute(sql.SQL(plan.rendered_sql))
                index = conn.execute(
                    """SELECT i.indexrelid::bigint AS index_oid FROM pg_index i
                       JOIN pg_class ix ON ix.oid = i.indexrelid
                       JOIN pg_namespace n ON n.oid = ix.relnamespace
                       WHERE n.nspname = %s AND ix.relname = %s""",
                    (plan.change.schema_name, plan.change.index_name),
                ).fetchone()
                if index is None:
                    raise DeploymentSafetyError("Index creation returned without a catalog entry")
                index_data = self._read_index(conn, index["index_oid"])
                if (index_data is None or not index_data["valid"] or not index_data["ready"]
                        or index_data["constraint_owned"] or index_data["method"] != "btree"
                        or index_data["unique"] or list(index_data["columns"]) != list(plan.change.columns)
                        or index_data["index_schema"] != plan.change.schema_name
                        or index_data["index_name"] != plan.change.index_name
                        or index_data["table_schema"] != plan.change.schema_name
                        or index_data["table_name"] != plan.change.table_name):
                    raise DeploymentSafetyError("Created index does not meet the verified postcondition")
                conn.execute("RESET ROLE")
                committed_at = datetime.now(UTC)
                receipt = {
                    "deployment_id": deployment_id,
                    "verification_id": plan.verification_id,
                    "target_id": self.config.target_id,
                    "database": self.config.database,
                    "system_identifier": self.config.system_identifier,
                    "change_digest": plan.change_digest,
                    "committed_at": committed_at.isoformat(),
                    "index_oid": int(index_data["index_oid"]),
                    "index_schema": index_data["index_schema"],
                    "index_name": index_data["index_name"],
                    "table_schema": index_data["table_schema"],
                    "table_name": index_data["table_name"],
                    "columns": list(index_data["columns"]),
                    "method": index_data["method"],
                    "unique": bool(index_data["unique"]),
                    "definition": index_data["definition"],
                }
                consume = conn.execute(
                    sql.SQL("""UPDATE {} SET consumed_at = now()
                        WHERE nonce = %s AND deployment_id = %s AND principal = %s
                          AND consumed_at IS NULL AND expires_at > now()""").format(
                              self.store.table("approval_nonces")),
                    (approval.nonce, UUID(deployment_id), approval.principal),
                )
                if consume.rowcount != 1:
                    raise DeploymentSafetyError("Approval nonce was concurrently consumed")
                update = conn.execute(
                    sql.SQL("""UPDATE {} SET state = 'pending_monitoring', receipt = %s::jsonb,
                            approval_consumed_at = now(), updated_at = now()
                        WHERE deployment_id = %s AND state = 'applying' AND receipt IS NULL""").format(
                            self.store.table("deployments")),
                    (DeploymentStore.encode(receipt), UUID(deployment_id)),
                )
                if update.rowcount != 1:
                    raise DeploymentSafetyError("Could not persist the unique deployment receipt")
                self.store.event(conn, deployment_id, "applied", principal=approval.principal,
                                 details={"index_oid": receipt["index_oid"], "change_digest": plan.change_digest})
            return receipt
        except Exception as exc:
            # DDL and receipt share a transaction. Reconcile before reporting a failed commit.
            try:
                reconciled = self.store.get(deployment_id)
                if reconciled["receipt"] is not None:
                    return reconciled["receipt"]
            except Exception:
                logger.exception("Could not reconcile deployment %s after an apply error", deployment_id)
            self._best_effort_audit(deployment_id, "apply_failed", {
                "error_type": type(exc).__name__, "sqlstate": getattr(exc, "sqlstate", None),
            }, approval.principal)
            raise

    def rollback_preview(self, deployment_id: str) -> dict[str, Any]:
        record = self.store.get(deployment_id)
        plan = DeploymentPlan.model_validate(record["plan"])
        receipt = record["receipt"]
        result = {
            "deployment_id": deployment_id,
            "target_id": plan.target_id,
            "preview": plan.rollback_preview,
            "requires_separate_approval": True,
            "safe_to_rollback": False,
            "policy_version": ROLLBACK_POLICY_VERSION,
            "index_oid": int(receipt["index_oid"]) if receipt else None,
            "index_schema": receipt["index_schema"] if receipt else None,
            "index_name": receipt["index_name"] if receipt else None,
            "index_definition_digest": index_definition_digest(receipt["definition"]) if receipt else None,
        }
        if receipt is not None and record["state"] != "rolled_back":
            try:
                result["safe_to_rollback"] = self.assert_receipt_index(deployment_id)
            except DeploymentSafetyError as exc:
                result["reason"] = str(exc)
        else:
            result["reason"] = "An active committed deployment receipt is required."
        return result

    def rollback(self, deployment_id: str, approval: RollbackApproval) -> dict[str, Any]:
        """Compensate by dropping only the exact index this deployment created."""
        from .policy import validate_rollback_approval

        if not isinstance(approval, RollbackApproval):
            raise TypeError("Rollback requires a signed RollbackApproval")
        record = self.store.get(deployment_id)
        receipt = record["receipt"]
        if record["state"] == "rolled_back" and record["rollback_receipt"] is not None:
            return record["rollback_receipt"]
        if (not receipt or record["state"] == "rolled_back"
                or not self._receipt_matches_plan(deployment_id, record)):
            raise ValueError("Only an active committed deployment can be rolled back")
        index_digest = index_definition_digest(receipt["definition"])
        validate_rollback_approval(
            approval,
            deployment_id=deployment_id,
            target_id=self.config.target_id,
            index_oid=int(receipt["index_oid"]),
            index_schema=receipt["index_schema"],
            index_name=receipt["index_name"],
            index_definition_digest=index_digest,
            trusted_keys=self.config.trusted_operator_keys,
        )
        self._verify_principal(approval.provenance, approval.principal)
        try:
            with self._connect() as conn:
                self._verify_target(conn)
                conn.execute("SELECT set_config('lock_timeout', %s, true)",
                             (f"{self.config.lock_timeout_ms}ms",))
                conn.execute("SELECT set_config('statement_timeout', %s, true)",
                             (f"{self.config.statement_timeout_ms}ms",))
                resource = f"{receipt['table_schema']}.{receipt['table_name']}"
                conn.execute("SELECT pg_advisory_xact_lock(hashtext(%s), hashtext(%s))",
                             (self.config.target_id, resource))
                deployment = conn.execute(
                    sql.SQL("SELECT state, receipt, rollback_receipt FROM {} "
                            "WHERE deployment_id = %s FOR UPDATE").format(
                                self.store.table("deployments")),
                    (UUID(deployment_id),),
                ).fetchone()
                if deployment is None:
                    raise KeyError("Deployment not found")
                if deployment["state"] == "rolled_back" and deployment["rollback_receipt"] is not None:
                    return deployment["rollback_receipt"]
                if deployment["state"] not in {"pending_monitoring", "applied", "recovered", "regressed", "inconclusive"}:
                    raise ValueError("Deployment is not in a rollback-eligible state")
                if deployment["receipt"] != receipt:
                    raise DeploymentSafetyError("Deployment receipt changed before rollback")
                conn.execute(sql.SQL("SET LOCAL ROLE {}").format(sql.Identifier(self.config.owner_role)))
                conn.execute(sql.SQL("LOCK TABLE {} IN SHARE MODE").format(
                    sql.Identifier(receipt["table_schema"], receipt["table_name"]),
                ))
                index_data = self._read_index(conn, int(receipt["index_oid"]))
                if not self._receipt_matches(conn, receipt):
                    raise DeploymentSafetyError("Index identity or definition drifted; rollback is unsafe")
                if index_data is None or index_data["constraint_owned"]:
                    raise DeploymentSafetyError("An index owned by a constraint cannot be automatically dropped")
                if approval.expires_at <= datetime.now(UTC) or not conn.execute(
                    "SELECT %s::timestamptz > now() AS current", (approval.expires_at,),
                ).fetchone()["current"]:
                    raise ValueError("Rollback approval expired while waiting for catalog locks")
                conn.execute(sql.SQL("DROP INDEX {}.{} RESTRICT").format(
                    sql.Identifier(receipt["index_schema"]), sql.Identifier(receipt["index_name"]),
                ))
                if self._read_index(conn, int(receipt["index_oid"])) is not None:
                    raise DeploymentSafetyError("Rollback did not remove the receipt's exact index OID")
                conn.execute("RESET ROLE")
                nonce = conn.execute(
                    sql.SQL("""INSERT INTO {} (nonce, deployment_id, principal, expires_at, consumed_at)
                        VALUES (%s, %s, %s, %s, now()) RETURNING nonce""").format(
                            self.store.table("approval_nonces")),
                    (approval.nonce, UUID(deployment_id), approval.principal, approval.expires_at),
                ).fetchone()
                if nonce is None:
                    raise DeploymentSafetyError("Rollback approval nonce could not be consumed")
                rollback_receipt = {
                    "deployment_id": deployment_id,
                    "target_id": self.config.target_id,
                    "index_oid": int(receipt["index_oid"]),
                    "index_schema": receipt["index_schema"],
                    "index_name": receipt["index_name"],
                    "index_definition_digest": index_digest,
                    "rolled_back_at": datetime.now(UTC).isoformat(),
                    "principal": approval.principal,
                }
                update = conn.execute(
                    sql.SQL("""UPDATE {} SET state = 'rolled_back', rollback_approval = %s::jsonb,
                        rollback_receipt = %s::jsonb, updated_at = now()
                        WHERE deployment_id = %s AND state <> 'rolled_back'""").format(
                            self.store.table("deployments")),
                    (DeploymentStore.encode(approval), DeploymentStore.encode(rollback_receipt), UUID(deployment_id)),
                )
                if update.rowcount != 1:
                    raise DeploymentSafetyError("Could not atomically persist rollback receipt")
                self.store.event(conn, deployment_id, "rolled_back", principal=approval.principal,
                                 details={"index_oid": receipt["index_oid"]})
            return rollback_receipt
        except Exception as exc:
            try:
                reconciled = self.store.get(deployment_id)
                if reconciled["state"] == "rolled_back" and reconciled["rollback_receipt"] is not None:
                    return reconciled["rollback_receipt"]
            except Exception:
                logger.exception("Could not reconcile rollback for deployment %s", deployment_id)
            self._best_effort_audit(deployment_id, "rollback_failed", {
                "error_type": type(exc).__name__, "sqlstate": getattr(exc, "sqlstate", None),
            }, approval.principal)
            raise

    def record_probe_baseline(self, deployment_id: str, baseline: Mapping[str, Any]) -> None:
        record = self.store.get(deployment_id)
        if record["state"] != "prepared" or record["baseline"] is not None:
            raise ValueError("Probe baseline can only be recorded once before approval")
        plan = DeploymentPlan.model_validate(record["plan"])
        artifact = self.registry.get(plan.verification_id)
        artifact.verify_signature(self.config.trusted_verifier_keys)
        probe = artifact.verification.lookup_probe
        if (probe is None or probe.column not in plan.change.columns
                or baseline.get("probe") != probe.model_dump(mode="json")):
            raise ValueError("Probe baseline is not bound to the signed verification lookup")
        sample = baseline.get("sample")
        workload = baseline.get("workload")
        if (not isinstance(sample, Mapping) or not isinstance(workload, str)
                or not re.fullmatch(r"[0-9a-f]{64}", workload)):
            raise ValueError("Probe baseline requires a sample and workload digest")
        p95_ms = sample.get("p95_ms")
        sample_count = sample.get("samples")
        matched_rows = sample.get("matched_rows")
        if (not isinstance(p95_ms, (int, float)) or isinstance(p95_ms, bool)
                or not math.isfinite(p95_ms) or p95_ms < 0
                or not isinstance(sample_count, int) or isinstance(sample_count, bool)
                or not 20 <= sample_count <= 100
                or not isinstance(matched_rows, int) or isinstance(matched_rows, bool)
                or matched_rows < 0):
            raise ValueError("Probe sample values do not meet the registered probe limits")
        self.store.record_probe_baseline(deployment_id, dict(baseline))

    def record_monitoring(self, deployment_id: str, report: Any) -> dict[str, Any]:
        value = report.model_dump(mode="json") if hasattr(report, "model_dump") else dict(report)
        if value.get("deployment_id") != deployment_id:
            raise ValueError("Monitoring result belongs to another deployment")
        record = self.store.get(deployment_id)
        if record["receipt"] is None:
            raise ValueError("Recovery cannot be recorded before the deployment has committed")
        artifact = self.registry.get(record["verification_id"])
        artifact.verify_signature(self.config.trusted_verifier_keys)
        if (value.get("incident_id") != artifact.incident_id
                or value.get("target_database") != self.config.database):
            raise ValueError("Monitoring result does not match the signed incident and configured target")
        if value.get("status") == "recovered":
            try:
                self.assert_receipt_index(deployment_id)
            except (DeploymentSafetyError, KeyError) as exc:
                value["status"] = "inconclusive"
                value["reason"] = "Recovery measurements were positive, but the committed index postcondition could not be verified."
                missing = list(value.get("missing_evidence", []))
                missing.append("The exact committed index OID and definition did not match its deployment receipt.")
                value["missing_evidence"] = missing[:10]
                self._best_effort_audit(deployment_id, "index_postcondition_failed", {
                    "reason": str(exc)[:300],
                })
        return self.store.set_monitoring(deployment_id, value)

    def status(self, deployment_id: str) -> dict[str, Any]:
        record = self.store.get(deployment_id)
        try:
            artifact = self.registry.get(record["verification_id"])
            record["verification"] = artifact.verification.model_dump(mode="json")
            record["probe"] = (artifact.verification.lookup_probe.model_dump(mode="json")
                               if artifact.verification.lookup_probe is not None else None)
            record["verification_threshold"] = {
                "before_p95_ms": artifact.verification.before.p95_latency_ms,
                "verified_after_p95_ms": artifact.verification.after.p95_latency_ms,
                "minimum_samples": min(artifact.verification.before.sample_count,
                                        artifact.verification.after.sample_count),
            }
        except (OSError, ValueError):
            record["verification"] = None
            record["probe"] = None
            record["verification_threshold"] = None
        if record["receipt"] is not None and record["state"] != "rolled_back":
            try:
                self.assert_receipt_index(deployment_id)
                record["index_postcondition"] = "verified"
            except DeploymentSafetyError:
                record["index_postcondition"] = "mismatch"
        else:
            record["index_postcondition"] = "not_applied"
        record["audit_events"] = self.store.events(deployment_id)
        return record

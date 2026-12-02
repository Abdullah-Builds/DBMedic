"""Durable deployment plans, receipts, approvals, and append-only audit events."""

from __future__ import annotations

import json
import re
from typing import Any
from uuid import UUID

import psycopg
from psycopg import sql
from psycopg.rows import dict_row


class DeploymentStore:
    """PostgreSQL journal owned by the isolated deployment-controller role."""

    def __init__(self, dsn: str, schema: str = "dbmedic_deployment") -> None:
        if not dsn:
            raise ValueError("Controller database DSN is required")
        if not re.fullmatch(r"[a-z][a-z0-9_]{0,62}", schema):
            raise ValueError("Invalid deployment journal schema")
        self.dsn = dsn
        self.schema = schema
        self.expected_database: str | None = None
        self.expected_system_identifier: str | None = None
        self.expected_writer_role: str | None = None

    def bind_target_identity(self, *, database: str, system_identifier: str,
                             writer_role: str = "dbmedic_controller") -> None:
        """Require every journal session to prove it reached the configured primary."""
        self.expected_database = database
        self.expected_system_identifier = system_identifier
        self.expected_writer_role = writer_role

    def connect(self) -> psycopg.Connection:
        conn = psycopg.connect(
            self.dsn, connect_timeout=5,
            options="-c statement_timeout=10000 -c lock_timeout=3000",
            row_factory=dict_row,
        )
        if self.expected_database is not None:
            try:
                identity = conn.execute(
                    "SELECT current_database() AS database, current_user AS role, "
                    "system_identifier::text AS system_identifier FROM pg_control_system()"
                ).fetchone()
                if (identity["database"] != self.expected_database
                        or identity["system_identifier"] != self.expected_system_identifier
                        or identity["role"] != self.expected_writer_role):
                    raise RuntimeError("Journal connection does not match configured database, cluster and role")
            except Exception:
                conn.close()
                raise
        return conn

    def table(self, name: str) -> sql.Identifier:
        return sql.Identifier(self.schema, name)

    def initialize(self) -> None:
        """Create journal tables inside a schema provisioned for the controller owner."""
        with self.connect() as conn:
            owner = conn.execute(
                "SELECT pg_get_userbyid(nspowner) FROM pg_namespace WHERE nspname = %s",
                (self.schema,),
            ).fetchone()
            if owner is None or owner["pg_get_userbyid"] != self.expected_writer_role:
                raise RuntimeError("Deployment journal schema must be pre-provisioned and owned by the controller role")
            conn.execute(sql.SQL("REVOKE ALL ON SCHEMA {} FROM PUBLIC").format(sql.Identifier(self.schema)))
            conn.execute(sql.SQL("""
                CREATE TABLE IF NOT EXISTS {} (
                    deployment_id uuid PRIMARY KEY,
                    verification_id text NOT NULL,
                    target_id text NOT NULL,
                    change_digest text NOT NULL,
                    state text NOT NULL CHECK (state IN (
                        'prepared', 'approved', 'applying', 'applied', 'pending_monitoring',
                        'recovered', 'regressed', 'inconclusive', 'rolling_back',
                        'rolled_back', 'failed'
                    )),
                    plan jsonb NOT NULL,
                    approval jsonb,
                    approval_nonce text UNIQUE,
                    approval_consumed_at timestamptz,
                    baseline jsonb,
                    receipt jsonb,
                    monitoring jsonb,
                    rollback_approval jsonb,
                    rollback_receipt jsonb,
                    created_at timestamptz NOT NULL DEFAULT now(),
                    updated_at timestamptz NOT NULL DEFAULT now(),
                    UNIQUE (verification_id, change_digest)
                )
            """).format(self.table("deployments")))
            conn.execute(sql.SQL("""
                CREATE TABLE IF NOT EXISTS {} (
                    event_id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
                    deployment_id uuid NOT NULL,
                    event_type text NOT NULL,
                    principal text,
                    details jsonb NOT NULL DEFAULT '{{}}'::jsonb,
                    created_at timestamptz NOT NULL DEFAULT now()
                )
            """).format(self.table("audit_events")))
            conn.execute(sql.SQL("""
                CREATE TABLE IF NOT EXISTS {} (
                    nonce text PRIMARY KEY,
                    deployment_id uuid NOT NULL,
                    principal text NOT NULL,
                    expires_at timestamptz NOT NULL,
                    consumed_at timestamptz
                )
            """).format(self.table("approval_nonces")))
            conn.execute(sql.SQL("REVOKE ALL ON ALL TABLES IN SCHEMA {} FROM PUBLIC").format(
                sql.Identifier(self.schema)))
            conn.execute(sql.SQL("""
                CREATE OR REPLACE FUNCTION {}() RETURNS trigger LANGUAGE plpgsql AS $$
                BEGIN
                    RAISE EXCEPTION 'deployment audit events are append-only';
                END;
                $$
            """).format(sql.Identifier(self.schema, "reject_audit_mutation")))
            conn.execute(sql.SQL("""
                DROP TRIGGER IF EXISTS audit_events_immutable ON {};
                CREATE TRIGGER audit_events_immutable
                BEFORE UPDATE OR DELETE ON {}
                FOR EACH ROW EXECUTE FUNCTION {}()
            """).format(
                self.table("audit_events"), self.table("audit_events"),
                sql.Identifier(self.schema, "reject_audit_mutation"),
            ))
            conn.execute(sql.SQL("""
                DROP TRIGGER IF EXISTS audit_events_no_truncate ON {};
                CREATE TRIGGER audit_events_no_truncate
                BEFORE TRUNCATE ON {}
                FOR EACH STATEMENT EXECUTE FUNCTION {}()
            """).format(
                self.table("audit_events"), self.table("audit_events"),
                sql.Identifier(self.schema, "reject_audit_mutation"),
            ))

    @staticmethod
    def encode(value: Any) -> str:
        if hasattr(value, "model_dump"):
            value = value.model_dump(mode="json")
        return json.dumps(value, sort_keys=True, separators=(",", ":"))

    @staticmethod
    def decode(row: dict[str, Any]) -> dict[str, Any]:
        result = dict(row)
        result["deployment_id"] = str(result["deployment_id"])
        for field in ("plan", "approval", "baseline", "receipt", "monitoring",
                      "rollback_approval", "rollback_receipt"):
            if result[field] is not None and isinstance(result[field], str):
                result[field] = json.loads(result[field])
        return result

    def event(self, conn: psycopg.Connection, deployment_id: str, event_type: str,
              *, principal: str | None = None, details: dict[str, Any] | None = None) -> None:
        conn.execute(sql.SQL("""
            INSERT INTO {} (deployment_id, event_type, principal, details)
            VALUES (%s, %s, %s, %s::jsonb)
        """).format(self.table("audit_events")),
            (UUID(deployment_id), event_type, principal, self.encode(details or {})))

    def audit(self, deployment_id: str, event_type: str, *, principal: str | None = None,
              details: dict[str, Any] | None = None) -> None:
        with self.connect() as conn:
            self.event(conn, deployment_id, event_type, principal=principal, details=details)

    def create_plan(self, plan: Any) -> dict[str, Any]:
        data = plan.model_dump(mode="json")
        with self.connect() as conn:
            row = conn.execute(sql.SQL("""
                INSERT INTO {} (deployment_id, verification_id, target_id, change_digest, state, plan)
                VALUES (%s, %s, %s, %s, 'prepared', %s::jsonb)
                ON CONFLICT (verification_id, change_digest) DO NOTHING RETURNING *
            """).format(self.table("deployments")), (
                UUID(data["deployment_id"]), data["verification_id"], data["target_id"],
                data["change_digest"], self.encode(data),
            )).fetchone()
            if row is None:
                row = conn.execute(sql.SQL("""
                    SELECT * FROM {} WHERE verification_id = %s AND change_digest = %s
                """).format(self.table("deployments")),
                    (data["verification_id"], data["change_digest"])).fetchone()
                stored_plan = row["plan"]
                if (stored_plan["target_id"] != data["target_id"]
                        or stored_plan["verification_id"] != data["verification_id"]
                        or stored_plan["change_digest"] != data["change_digest"]
                        or stored_plan["rendered_sql"] != data["rendered_sql"]
                        or stored_plan["change"] != data["change"]):
                    raise ValueError("A different plan already exists for this verified change")
                return self.decode(row)
            self.event(conn, data["deployment_id"], "prepared", details={
                "verification_id": data["verification_id"], "change_digest": data["change_digest"],
            })
            return self.decode(row)

    def save_approval(self, deployment_id: str, approval: Any) -> dict[str, Any]:
        value = approval.model_dump(mode="json")
        with self.connect() as conn:
            row = conn.execute(sql.SQL("""
                SELECT state FROM {} WHERE deployment_id = %s FOR UPDATE
            """).format(self.table("deployments")), (UUID(deployment_id),)).fetchone()
            if row is None or row["state"] != "prepared":
                raise ValueError("Deployment is not awaiting approval")
            conn.execute(sql.SQL("""
                INSERT INTO {} (nonce, deployment_id, principal, expires_at)
                VALUES (%s, %s, %s, %s)
            """).format(self.table("approval_nonces")), (
                value["nonce"], UUID(deployment_id), value["principal"], value["expires_at"],
            ))
            conn.execute(sql.SQL("""
                UPDATE {} SET state = 'approved', approval = %s::jsonb,
                    approval_nonce = %s, updated_at = now()
                WHERE deployment_id = %s
            """).format(self.table("deployments")), (
                self.encode(value), value["nonce"], UUID(deployment_id),
            ))
            self.event(conn, deployment_id, "approved", principal=value["principal"],
                       details={"nonce": value["nonce"]})
        return self.get(deployment_id)

    def get(self, deployment_id: str) -> dict[str, Any]:
        with self.connect() as conn:
            row = conn.execute(sql.SQL("SELECT * FROM {} WHERE deployment_id = %s").format(
                self.table("deployments")), (UUID(deployment_id),)).fetchone()
        if row is None:
            raise KeyError("Deployment not found")
        return self.decode(row)

    def record_probe_baseline(self, deployment_id: str, baseline: dict[str, Any]) -> None:
        with self.connect() as conn:
            cursor = conn.execute(sql.SQL("""
                UPDATE {} SET baseline = %s::jsonb, updated_at = now()
                WHERE deployment_id = %s AND state = 'prepared' AND baseline IS NULL
            """).format(self.table("deployments")), (self.encode(baseline), UUID(deployment_id)))
            if cursor.rowcount != 1:
                raise ValueError("Baseline is already captured or deployment is not prepared")
            self.event(conn, deployment_id, "baseline_captured",
                       details={"workload": baseline.get("workload")})

    def events(self, deployment_id: str) -> list[dict[str, Any]]:
        with self.connect() as conn:
            rows = conn.execute(sql.SQL("""
                SELECT event_id, deployment_id, event_type, principal, details, created_at
                FROM {} WHERE deployment_id = %s ORDER BY event_id
            """).format(self.table("audit_events")), (UUID(deployment_id),)).fetchall()
        return [dict(row) for row in rows]

    def set_monitoring(self, deployment_id: str, report: Any) -> dict[str, Any]:
        value = report.model_dump(mode="json") if hasattr(report, "model_dump") else report
        state = value.get("status")
        if state not in {"recovered", "regressed", "inconclusive"}:
            raise ValueError("Invalid monitoring status")
        with self.connect() as conn:
            cursor = conn.execute(sql.SQL("""
                UPDATE {} SET state = %s, monitoring = %s::jsonb, updated_at = now()
                WHERE deployment_id = %s AND state IN ('pending_monitoring', 'inconclusive')
                  AND receipt IS NOT NULL
            """).format(self.table("deployments")),
                (state, self.encode(value), UUID(deployment_id)))
            if cursor.rowcount != 1:
                raise ValueError("Deployment has no committed receipt awaiting monitoring")
            self.event(conn, deployment_id, f"monitoring_{state}", details={"status": state})
        return self.get(deployment_id)

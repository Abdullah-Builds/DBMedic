"""Verify that the recovery probe uses the selected PostgreSQL target and role."""

import os
from uuid import uuid4

import psycopg
import pytest
from psycopg import sql

from src.dbmedic.deployment.probe import sample_lookup


def test_lookup_samples_and_rejects_wrong_identity():
    dsn = os.getenv("DBMEDIC_DEPLOYMENT_TEST_ADMIN_DSN")
    if not dsn:
        pytest.skip("Requires disposable PostgreSQL")
    table = "probe_" + uuid4().hex
    identifier = sql.Identifier("public", table)
    with psycopg.connect(dsn, autocommit=True) as admin:
        cluster_id, database, role = admin.execute(
            "SELECT system_identifier::text, current_database(), current_user FROM pg_control_system()"
        ).fetchone()
        admin.execute(sql.SQL("CREATE TABLE {} (lookup_key integer)").format(identifier))
        try:
            admin.execute(sql.SQL("INSERT INTO {} VALUES (42), (42), (0)").format(identifier))
            arguments = {"cluster_id": cluster_id, "database": database, "role": role,
                         "schema": "public", "table": table, "column": "lookup_key", "value": 42}
            result = sample_lookup(dsn, **arguments)
            assert result.samples == 20
            assert result.matched_rows == 2
            assert result.p95_ms > 0
            with pytest.raises(ValueError, match="wrong PostgreSQL target or role"):
                sample_lookup(dsn, **(arguments | {"cluster_id": "wrong"}))
        finally:
            admin.execute(sql.SQL("DROP TABLE {}").format(identifier))

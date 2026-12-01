"""Serve fixed read-only diagnostics against the configured PostgreSQL target."""

import os
from typing import Annotated, Literal

import psycopg
from mcp.server.fastmcp import FastMCP
from psycopg import sql
from psycopg.rows import dict_row
from pydantic import Field

from ..context import OLIST_CATALOG
from .common import ToolObservation, observation

server = FastMCP("dbmedic-postgres")
TABLES = tuple(table.name for table in OLIST_CATALOG)
Limit = Annotated[int, Field(ge=1, le=25)]


def target():
    return os.environ["DBMEDIC_TARGET_DATABASE"], os.environ["DBMEDIC_SCHEMA"]


def connection():
    database, _ = target()
    conn = psycopg.connect(
        os.environ["DBMEDIC_DIAGNOSTIC_DSN"], dbname=database, connect_timeout=3,
        options="-c default_transaction_read_only=on -c statement_timeout=3000 "
                "-c lock_timeout=1000 -c search_path=pg_catalog",
        row_factory=dict_row,
    )
    try:
        role = conn.execute("""
            SELECT rolname, rolsuper, rolcreaterole, rolcreatedb, rolreplication, rolbypassrls
            FROM pg_roles WHERE rolname = current_user
        """).fetchone()
        if role["rolname"] != "dbmedic_diagnostic" or any(
            value for key, value in role.items() if key != "rolname"
        ):
            raise PermissionError("The DSN must use the dedicated diagnostic role")
    except BaseException:
        conn.close()
        raise
    return conn


def examine(query, params, limit):
    with connection() as conn:
        rows = conn.execute(query, (*params, limit + 1)).fetchall()
    return observation("postgresql", target()[0], truncated=len(rows) > limit, rows=rows[:limit])


@server.tool()
def active_queries(limit: Limit = 15) -> ToolObservation:
    """Inspect live client sessions, transaction ages, query ages and wait states."""
    return examine("""
        SELECT pid, state, wait_event_type, wait_event,
            extract(epoch FROM now() - xact_start)::float8 AS transaction_age_seconds,
            CASE WHEN state = 'active' THEN
                extract(epoch FROM now() - query_start)::float8 END AS query_age_seconds
        FROM pg_stat_activity
        WHERE datname = current_database() AND backend_type = 'client backend'
          AND pid <> pg_backend_pid()
        ORDER BY xact_start NULLS LAST, pid LIMIT %s
    """, (), limit)


@server.tool()
def lock_waits(limit: Limit = 15) -> ToolObservation:
    """Find currently blocked sessions and their blocking process IDs."""
    return examine("""
        SELECT a.pid AS blocked_pid, b.pid AS blocking_pid,
            a.wait_event_type, a.wait_event, blocker.state AS blocker_state,
            extract(epoch FROM now() - blocker.xact_start)::float8 AS blocker_transaction_age_seconds
        FROM pg_stat_activity a
        CROSS JOIN LATERAL unnest(pg_blocking_pids(a.pid)) AS b(pid)
        LEFT JOIN pg_stat_activity blocker ON blocker.pid = b.pid
        WHERE a.datname = current_database() AND a.wait_event_type = 'Lock'
        ORDER BY a.pid, b.pid LIMIT %s
    """, (), limit)


INDEX_QUERY = """
    SELECT n.nspname AS schema_name, t.relname AS relation,
        i.relname AS name, x.indisvalid AS valid,
        ARRAY(SELECT a.attname::text FROM unnest(x.indkey) WITH ORDINALITY AS k(num, pos)
              JOIN pg_attribute a ON a.attrelid = t.oid AND a.attnum = k.num
              WHERE k.pos <= x.indnkeyatts ORDER BY k.pos) AS columns,
        x.indisprimary AS primary_key,
        x.indpred IS NOT NULL AS is_partial,
        x.indexprs IS NOT NULL AS has_expression
    FROM pg_index x JOIN pg_class t ON t.oid = x.indrelid
    JOIN pg_class i ON i.oid = x.indexrelid JOIN pg_namespace n ON n.oid = t.relnamespace
    WHERE n.nspname = %s AND t.relname = ANY(%s)
    ORDER BY t.relname, i.relname LIMIT %s
"""


@server.tool()
def list_indexes(relation: str, limit: Limit = 15) -> ToolObservation:
    """List indexes for an approved Olist relation, optionally schema-qualified."""
    schema = target()[1]
    if "." in relation:
        relation_schema, relation = relation.rsplit(".", 1)
        if relation_schema != schema:
            raise ValueError("Relation schema does not match the configured target")
    if relation not in TABLES:
        raise ValueError("Unknown Olist relation")
    return examine(INDEX_QUERY, (schema, [relation]), limit)


@server.tool()
def database_overview() -> ToolObservation:
    """Inspect server version, connection capacity and Olist relation columns."""
    database, schema = target()
    with connection() as conn:
        settings = conn.execute("""
            SELECT current_setting('server_version') AS postgres_version,
                current_setting('max_connections')::int AS max_connections,
                current_setting('superuser_reserved_connections')::int +
                    coalesce(current_setting('reserved_connections', true)::int, 0) AS reserved_slots,
                count(*) FILTER (WHERE backend_type = 'client backend'
                    AND pid <> pg_backend_pid()) AS client_sessions,
                count(*) FILTER (WHERE backend_type = 'client backend'
                    AND datname = current_database() AND pid <> pg_backend_pid()) AS target_client_sessions
            FROM pg_stat_activity
        """).fetchone()
        columns = conn.execute("""
            SELECT c.relname AS relation, a.attname AS name, format_type(a.atttypid, a.atttypmod) AS postgres_type
            FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
            JOIN pg_attribute a ON a.attrelid = c.oid
            WHERE n.nspname = %s AND c.relname = ANY(%s) AND a.attnum > 0 AND NOT a.attisdropped
            ORDER BY c.relname, a.attnum LIMIT 169
        """, (schema, list(TABLES))).fetchall()
        indexes = conn.execute(INDEX_QUERY, (schema, list(TABLES), 26)).fetchall()
    settings["usable_slots"] = settings["max_connections"] - settings["reserved_slots"]
    return observation("postgresql", database, truncated=len(columns) > 168 or len(indexes) > 25,
                       schema_name=schema, columns=columns[:168], indexes=indexes[:25], **settings)


@server.tool()
def explain_lookup(
    lookup: Literal["order_by_id", "orders_by_customer"],
    value: Annotated[str, Field(pattern=r"^[0-9a-fA-F]{32}$")],
) -> ToolObservation:
    """Get an estimated plan for a registered Olist order lookup."""
    column = "order_id" if lookup == "order_by_id" else "customer_id"
    statement = sql.SQL("EXPLAIN (FORMAT JSON, COSTS TRUE) SELECT {} FROM {} WHERE {} = %s").format(
        sql.Identifier("order_id"),
        sql.Identifier(target()[1], "olist_orders_dataset"),
        sql.Identifier(column),
    )
    with connection() as conn:
        result = conn.execute(statement, (value,)).fetchone()["QUERY PLAN"][0]["Plan"]

    def summarize(node, depth=0):
        keys = ("Node Type", "Relation Name", "Index Name", "Plan Rows", "Startup Cost", "Total Cost")
        data = {key: node[key] for key in keys if key in node}
        children = node.get("Plans", [])
        if depth < 4 and children:
            data["Plans"] = [summarize(child, depth + 1) for child in children[:4]]
        return data

    return observation("postgresql", target()[0], lookup=lookup, plan=summarize(result))


if __name__ == "__main__":
    server.run()

"""Verify approved fixes against a replayed sandbox incident."""

import json
import re
import statistics
import uuid
from datetime import UTC, datetime
from pathlib import Path

from psycopg import sql

from ..agents.schemas import InvestigationReport
from ..remediation.engine import execute_approved_sql
from ..sandbox.replay import recorded_incident

# One plain index on the replayed table. Anything else could alter objects the checks do not cover.
APPROVED_SQL = re.compile(
    r"\s*CREATE\s+INDEX\s+(?:(?:IF\s+NOT\s+EXISTS\s+)?[a-z_][a-z0-9_]*\s+)?ON\s+\{\{incident_table\}\}\s*"
    r"(?:USING\s+btree\s*)?\(\s*[a-z_][a-z0-9_]*(?:\s*,\s*[a-z_][a-z0-9_]*)*\s*\)\s*;?\s*",
    re.IGNORECASE,
)
INDEX_NODES = {"Index Scan", "Index Only Scan", "Bitmap Index Scan"}


def _plan_nodes(plan):
    yield plan
    for child in plan.get("Plans", ()):
        yield from _plan_nodes(child)


def _measure(connection, schema, lookup_key):
    table = sql.Identifier(schema, "incident_rows")
    workload = sql.SQL(
        "EXPLAIN (ANALYZE, BUFFERS, FORMAT JSON) "
        "SELECT * FROM {} WHERE lookup_key = %s"
    ).format(table)
    measurements = [
        connection.execute(workload, (lookup_key,)).fetchone()[0][0]
        for _ in range(5)
    ]
    plan = measurements[-1]
    execution_time = statistics.median(item["Execution Time"] for item in measurements)
    data = connection.execute(
        sql.SQL("SELECT count(*), sum(id), sum(lookup_key), "
                "md5(string_agg(id::text || ':' || lookup_key::text || ':' || payload, ',' ORDER BY id)) "
                "FROM {}").format(table),
    ).fetchone()
    rows = connection.execute(
        sql.SQL("SELECT id, lookup_key, payload FROM {} WHERE lookup_key = %s ORDER BY id").format(table),
        (lookup_key,),
    ).fetchall()
    return {
        "plan": plan["Plan"],
        "execution_time_ms": execution_time,
        "buffers": plan["Plan"].get("Shared Hit Blocks", 0) + plan["Plan"].get("Shared Read Blocks", 0),
        "fingerprint": list(data),
        "result_rows": [list(row) for row in rows],
    }


def verify_remediation(sandbox, records: Path, incident_id: str, recommendation_path: Path) -> dict:
    """Apply agent SQL to the active missing-index replay; commit only verified fixes."""
    result = {
        "verification_id": str(uuid.uuid4()),
        "incident_id": incident_id,
        "status": "rejected",
        "success": False,
        "reason": None,
        "before": None,
        "after": None,
        "performance": None,
        "correctness": None,
        "sql_committed": False,
        "sql_rolled_back": False,
        "created_at": datetime.now(UTC).isoformat(),
    }
    sql_attempted = False
    try:
        if str(uuid.UUID(incident_id)) != incident_id:
            raise ValueError("Incident ID must be a canonical UUID")
        recommendation_data = json.loads(recommendation_path.read_text(encoding="utf-8"))
        recommendation = InvestigationReport.model_validate(
            recommendation_data.get("report", recommendation_data)
        )
        if recommendation.incident_id != incident_id or recommendation.status != "diagnosed":
            raise ValueError("A diagnosed report for the selected incident is required")
        remediation = recommendation.remediation
        if remediation is None or not remediation.sql:
            raise ValueError("The agent report has no executable remediation.sql")
        identity = sandbox.assert_sandbox()
        snapshot_id = sandbox.baseline()
        incident_scenario, parameters, _ = recorded_incident(
            records, incident_id, sandbox.snapshot(snapshot_id)[1]["source_database"], None,
        )
        if incident_scenario != "missing-index":
            raise ValueError("Verification currently supports missing-index incidents only")
        if remediation.sql.count("{{incident_table}}") != 1:
            raise ValueError("Missing-index SQL must target {{incident_table}} exactly once")
        if not APPROVED_SQL.fullmatch(remediation.sql):
            raise ValueError("Missing-index SQL must be a single plain CREATE INDEX statement")
        replay = json.loads((sandbox.state_dir / "replay.json").read_text(encoding="utf-8"))
        if (replay.get("state") != "completed" or replay.get("incident_id") != incident_id
            or replay.get("snapshot_id") != snapshot_id or replay.get("scenario") != incident_scenario):
            raise ValueError("Replay this incident from the active snapshot before verifying a fix")
        schema = replay.get("symptoms", {}).get("schema", "")
        if not re.fullmatch(r"dbmedic_fault_[0-9a-f]{12}", schema):
            raise ValueError("Replay fixture schema could not be verified")

        from ..sandbox.replay import Replay

        client = Replay(sandbox)
        if client.identity != identity:
            raise ValueError("Sandbox identity changed during verification")
        with (
            client.sandbox_connect(application_name="dbmedic-verification") as connection,
            connection.transaction(),
        ):
            connection.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ")
            connection.execute(
                sql.SQL("LOCK TABLE {} IN SHARE MODE").format(sql.Identifier(schema, "incident_rows"))
            )
            before = _measure(connection, schema, parameters["lookup_key"])
            if before["plan"]["Node Type"] != "Seq Scan":
                raise ValueError("Original sequential-scan symptom is not present")
            result["before"] = {key: value for key, value in before.items()
                                 if key not in {"fingerprint", "result_rows"}}
            sql_attempted = True
            statement = remediation.sql.replace(
                "{{incident_table}}",
                sql.Identifier(schema, "incident_rows").as_string(connection),
            )
            execute_approved_sql(connection, statement)
            after = _measure(connection, schema, parameters["lookup_key"])
            result["after"] = {key: value for key, value in after.items()
                                if key not in {"fingerprint", "result_rows"}}
            integrity_ok = before["fingerprint"] == after["fingerprint"]
            results_match = before["result_rows"] == after["result_rows"]
            indexed = any(node["Node Type"] in INDEX_NODES
                          for node in _plan_nodes(after["plan"]))
            faster = after["execution_time_ms"] < before["execution_time_ms"]
            result["correctness"] = {
                "data_unchanged": integrity_ok,
                "workload_rows_unchanged": results_match,
                "query_succeeded": True,
            }
            result["performance"] = {
                "improved": faster,
                "change_percent": round(
                    (after["execution_time_ms"] - before["execution_time_ms"])
                    / max(before["execution_time_ms"], 0.001) * 100, 2,
                ),
                "index_used": indexed,
            }
            if not (integrity_ok and results_match and indexed and faster):
                raise ValueError("Fix failed symptom, performance, or correctness checks; transaction rolled back")
        result.update(status="verified", success=True, reason="All sandbox checks passed", sql_committed=True)
    except Exception as exc:  # noqa: BLE001 - Persist rejected verification attempts.
        result["reason"] = str(exc) if isinstance(exc, ValueError) else f"Verification failed ({type(exc).__name__})"
        result["sql_rolled_back"] = sql_attempted

    report_dir = sandbox.state_dir / "verification"
    report_dir.mkdir(parents=True, exist_ok=True)
    report_path = report_dir / f"{result['verification_id']}.json"
    report_path.write_text(json.dumps(result, indent=2), encoding="utf-8")
    result["report"] = str(report_path)
    return result

"""Exercise two disposable Compose clusters in the sandbox CI job."""

import json
import os
import subprocess
import sys
import time
import uuid

import pytest

from src.dbmedic.sandbox.manager import ADMIN, MAIN, SANDBOX, WORKING_DB, Sandbox


def test_sandbox_lifecycle(tmp_path, monkeypatch):
    project = os.getenv("DBMEDIC_SANDBOX_TEST_PROJECT")
    if not project:
        pytest.skip("Requires the dedicated sandbox Compose fixture")
    sandbox = Sandbox(project, tmp_path)
    def main_sql(query):
        return sandbox.execute(
            MAIN, "sh", "-ec",
            'exec psql -XAt -v ON_ERROR_STOP=1 -U "$POSTGRES_USER" -d "$POSTGRES_DB" -c "$1"',
            "psql", query,
        ).decode().splitlines()

    with sandbox.exclusive():
        main_sql("CREATE TABLE fixture (id serial PRIMARY KEY, tag text NOT NULL UNIQUE)")
        main_sql("INSERT INTO fixture (tag) VALUES ('snapshot')")
        snapshot = sandbox.capture()
        sandbox.restore(snapshot["snapshot_id"])
        assert sandbox.sql("SELECT tag FROM fixture", WORKING_DB) == "snapshot"
        assert sandbox.sql("SELECT last_value FROM fixture_id_seq", WORKING_DB) == "1"
        sandbox.sql("UPDATE fixture SET tag = 'sandbox change'", WORKING_DB)
        main_sql("INSERT INTO fixture (tag) VALUES ('after snapshot')")
        assert sandbox.sql("SELECT count(*) FROM fixture", WORKING_DB) == "1"
        sandbox.restore(sandbox.baseline())
        assert sandbox.sql("SELECT tag FROM fixture", WORKING_DB) == "snapshot"
        archive = sandbox.snapshots / snapshot["snapshot_id"] / "database.dump"
        with archive.open("ab") as file:
            file.write(b"corruption")
        with pytest.raises(ValueError, match="checksum"):
            sandbox.restore(snapshot["snapshot_id"])
        with archive.open("r+b") as file:
            file.truncate(archive.stat().st_size - len(b"corruption"))
        assert sandbox.sql("SELECT tag FROM fixture", WORKING_DB) == "snapshot"

    records = tmp_path / "incidents.jsonl"
    monkeypatch.setenv("MAIN_DATABASE_URL", f"postgresql://fixture@localhost:5432/{snapshot['source_database']}")
    base = [sys.executable, "-m", "src.dbmedic.sandbox.manager", "--project", project, "--state-dir", str(tmp_path)]
    for scenario, args in (
        ("missing-index", {"rows": 50000, "lookup_key": 42}),
        ("lock-contention", {"duration_seconds": 15}),
        ("long-transaction", {"duration_seconds": 15}),
        ("connection-saturation", {"duration_seconds": 15, "connections": 80, "safety_slots": 5}),
    ):
        incident = str(uuid.uuid4())
        records.write_text(json.dumps({
            "incident_id": incident, "scenario": scenario, "parameters": args, "status": "completed",
            "target": {"database": snapshot["source_database"], "host": "localhost", "port": 5432},
        }) + "\n", encoding="utf-8")
        command = [*base, "replay", "--incident-id", incident, "--records", str(records)]
        if scenario == "missing-index":
            result = json.loads(subprocess.check_output(command, timeout=60))
            schema = result["symptoms"]["schema"]
            sandbox.execute(
                SANDBOX, "psql", "-X", "-v", "ON_ERROR_STOP=1", "-U", ADMIN, "-d", WORKING_DB, "-c",
                f"CREATE INDEX remediation_lookup ON {schema}.incident_rows (lookup_key)",
            )
            plan = sandbox.sql(f"EXPLAIN SELECT * FROM {schema}.incident_rows WHERE lookup_key = 42", WORKING_DB)
            assert "Index Scan" in plan
        else:
            with subprocess.Popen(command, stdout=subprocess.PIPE) as worker:
                try:
                    deadline = time.monotonic() + 45
                    while time.monotonic() < deadline and worker.poll() is None:
                        status = json.loads(subprocess.check_output([*base, "status"], timeout=10))
                        if status.get("incident_id") == incident and status["state"] == "ready":
                            break
                        time.sleep(0.2)
                    else:
                        pytest.fail(f"{scenario} never became ready")
                    app = f"dbmedic-fault-{status['run_id'][:8]}"
                    assert int(sandbox.sql(
                        f"SELECT count(*) FROM pg_stat_activity WHERE application_name LIKE '{app}%'"
                    )) > 0
                    symptoms = status["symptoms"]
                    if scenario == "lock-contention":
                        assert sandbox.sql(
                            "SELECT count(*) FROM pg_stat_activity WHERE wait_event_type = 'Lock' "
                            f"AND application_name = '{app}-waiter' "
                            f"AND {symptoms['holder_pid']} = ANY(pg_blocking_pids(pid))"
                        ) == "1"
                    elif scenario == "long-transaction":
                        assert sandbox.sql(
                            f"SELECT count(*) FROM pg_stat_activity WHERE pid = {symptoms['pid']} "
                            "AND xact_start IS NOT NULL"
                        ) == "1"
                    else:
                        assert symptoms["observed_connections"] == args["connections"]
                        assert symptoms["remaining_slots"] >= args["safety_slots"]
                    subprocess.run([*base, "stop"], check=True, timeout=10)
                    output, _ = worker.communicate(timeout=20)
                    assert worker.returncode == 0
                    assert json.loads(output)["state"] == "stopped"
                    assert sandbox.sql(
                        f"SELECT count(*) FROM pg_stat_activity WHERE application_name LIKE '{app}%'"
                    ) == "0"
                finally:
                    if worker.poll() is None:
                        worker.terminate()
        subprocess.run([*base, "reset"], check=True, timeout=60)
        assert sandbox.sql("SELECT tag FROM fixture", WORKING_DB) == "snapshot"

    subprocess.run([*sandbox.compose, "stop", SANDBOX], check=True, timeout=30)
    assert main_sql("SELECT tag FROM fixture ORDER BY id") == ["snapshot", "after snapshot"]
    subprocess.run([*sandbox.compose, "up", "-d", "--wait", SANDBOX], check=True, timeout=60)
    assert sandbox.sql("SELECT tag FROM fixture", WORKING_DB) == "snapshot"

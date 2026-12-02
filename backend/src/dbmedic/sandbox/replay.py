"""Replay recorded experiments with sandbox-only connections and status."""

import json
import os
import time
import uuid
from pathlib import Path

import psycopg
from psycopg import sql
from sqlalchemy.engine import make_url

from ..fault_injection.injector import (
    LAB_ROWS,
    MAX_DURATION_SECONDS,
    FaultInjector,
    connection_settings,
)
from .manager import EXPERIMENT_ROLE, WORKING_DB, now


def bounded(parameters, name, minimum, maximum):
    value = parameters.get(name)
    if type(value) is not int or not minimum <= value <= maximum:
        raise ValueError(f"{name} must be an integer from {minimum} to {maximum}")
    return value


def recorded_incident(path, incident_id, database, duration_override):
    if str(uuid.UUID(incident_id)) != incident_id:
        raise ValueError("Incident ID must be a canonical UUID")
    with path.open(encoding="utf-8") as records:
        match = next((record for line in records if line.strip()
                      if (record := json.loads(line))["incident_id"] == incident_id), None)
    if match is None or match.get("status") != "completed":
        raise ValueError("A completed source incident is required")
    target = match.get("target", {})
    _, _, configured_target = connection_settings()
    if target.get("database") != database or target != configured_target:
        raise ValueError("Incident source does not match the snapshot database and configured main endpoint")
    scenario = match["scenario"]
    parameters = match["parameters"]
    if scenario == "missing-index":
        if duration_override is not None:
            raise ValueError("The missing-index fixture remains until reset")
        return scenario, {
            "lookup_key": bounded(parameters, "lookup_key", 0, 999),
            "rows": bounded(parameters, "rows", 1, LAB_ROWS),
        }, None
    if scenario not in {"lock-contention", "long-transaction", "connection-saturation"}:
        raise ValueError("Unsupported incident scenario")
    original = bounded(parameters, "duration_seconds", 1, MAX_DURATION_SECONDS)
    duration = original if duration_override is None else bounded(
        {"duration_seconds": duration_override}, "duration_seconds", 1, MAX_DURATION_SECONDS,
    )
    effective = {"duration_seconds": duration}
    if scenario == "connection-saturation":
        effective.update(
            connections=bounded(parameters, "connections", 1, 90),
            safety_slots=max(1, bounded(parameters, "safety_slots", 0, 50)),
        )
    return scenario, effective, original


def replay_status(directory: Path, *, stop=False):
    path = directory / "replay.json"
    if not path.exists():
        return {"state": "idle"}
    record = json.loads(path.read_text(encoding="utf-8"))
    if stop and record["state"] in {"starting", "ready"} and record["scenario"] != "missing-index":
        (directory / f"stop-{record['run_id']}").touch()
        return record | {"stop_requested": True}
    return record


class Replay(FaultInjector):
    def __init__(self, sandbox):
        self.directory = sandbox.state_dir
        self.sandbox = sandbox
        self.identity = sandbox.assert_sandbox()
        url = make_url(os.environ.get("SANDBOX_DATABASE_URL", ""))
        if (url.host not in {"127.0.0.1", "localhost"} or url.database != WORKING_DB
            or url.username != EXPERIMENT_ROLE or url.query or not url.password):
            raise ValueError("SANDBOX_DATABASE_URL must use the local sandbox experiment login")
        self.dsn = url.set(drivername="postgresql").render_as_string(hide_password=False)
        super().__init__(
            record_path=self.directory / "incidents.jsonl", connector=self.sandbox_connect,
            target={"database": WORKING_DB, "host": url.host, "port": url.port},
        )

    def sandbox_connect(self, **kwargs):
        kwargs.setdefault("connect_timeout", 5)
        conn = psycopg.connect(self.dsn, **kwargs)
        try:
            identity = conn.execute(
                "SELECT system_identifier::text, current_database(), current_user FROM pg_control_system()"
            ).fetchone()
            if identity != (self.identity, WORKING_DB, EXPERIMENT_ROLE):
                raise RuntimeError("Replay refused a connection outside the verified sandbox")
            if not conn.autocommit:
                conn.rollback()
        except BaseException:
            conn.close()
            raise
        return conn

    def publish(self, **fields):
        self.status.update(fields)
        path = self.directory / f"replay-{self.status['run_id']}.tmp"
        path.write_text(json.dumps(self.status), encoding="utf-8")
        path.replace(self.directory / "replay.json")

    def run(self, records, incident_id, duration_override):
        snapshot_id = self.sandbox.baseline()
        _, manifest = self.sandbox.snapshot(snapshot_id)
        scenario, parameters, original = recorded_incident(
            records, incident_id, manifest["source_database"], duration_override,
        )
        run_id = str(uuid.uuid4())
        self.stop_file = self.directory / f"stop-{run_id}"
        self.status = {}
        self.publish(
            state="starting", run_id=run_id, incident_id=incident_id, snapshot_id=snapshot_id,
            scenario=scenario, parameters=parameters, original_duration_seconds=original, started_at=now(),
        )
        try:
            symptoms = getattr(self, f"inject_{scenario.replace('-', '_')}")(run_id, parameters)
        except KeyboardInterrupt:
            self.publish(state="stopped", finished_at=now())
            raise
        except Exception as exc:  # noqa: BLE001 - save the terminal state for unexpected worker errors.
            self.publish(state="failed", finished_at=now(), error=type(exc).__name__)
            raise RuntimeError(f"Replay failed: {exc}" if isinstance(exc, (ValueError, RuntimeError, TimeoutError))
                               else f"Replay failed ({type(exc).__name__})") from None
        else:
            state = "stopped" if self.stop_file.exists() else "completed"
            self.publish(state=state, finished_at=now(), symptoms=symptoms)
            return self.status
        finally:
            with self.record_path.open("a", encoding="utf-8") as output:
                output.write(json.dumps(self.status) + "\n")
            self.stop_file.unlink(missing_ok=True)

    def hold(self, duration, symptoms):
        self.publish(state="ready", ready_at=now(), symptoms=symptoms)
        deadline = time.monotonic() + duration
        while (remaining := deadline - time.monotonic()) > 0 and not self.stop_file.exists():
            time.sleep(min(remaining, 0.2))

    def inject_long_transaction(self, incident_id, parameters):
        app = self.application_name(incident_id)
        with self.connect(application_name=app, autocommit=True) as holder:
            holder.execute("BEGIN")
            holder.execute("SELECT txid_current()")
            pid = holder.info.backend_pid
            with self.connect(application_name=app + "-observer") as observer:
                row = observer.execute(
                    "SELECT state, xact_start FROM pg_stat_activity WHERE pid = %s", (pid,)
                ).fetchone()
            if not row or row[1] is None:
                raise RuntimeError("Sandbox transaction was not observed")
            symptoms = {"pid": pid, "state": row[0], "transaction_started_at": row[1].isoformat()}
            self.hold(parameters["duration_seconds"], symptoms)
        return symptoms

    def inject_missing_index(self, incident_id, parameters):
        schema = self.lab_schema()
        table = sql.Identifier(schema, "incident_rows")
        with self.connect() as conn:
            self.populate_lab_table(conn, schema, parameters["rows"])
            conn.execute(sql.SQL("ANALYZE {}").format(table))
        try:
            with self.connect() as observer:
                row = observer.execute(
                    sql.SQL("EXPLAIN (FORMAT JSON) SELECT * FROM {} WHERE lookup_key = %s").format(table),
                    (parameters["lookup_key"],),
                ).fetchone()
                plan = row[0][0]["Plan"]["Node Type"]
            if plan != "Seq Scan":
                raise RuntimeError("Expected a sequential scan")
        except BaseException:
            self.drop_lab_schema(schema, self.application_name(incident_id))
            raise
        return {"schema": schema, "table": "incident_rows", "node_type": plan, "index_present": False}

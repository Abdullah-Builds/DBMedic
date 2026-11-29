"""Run bounded PostgreSQL incidents against the configured main database."""

from __future__ import annotations

import argparse
import json
import os
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime
from pathlib import Path
from threading import Event
from typing import Any

import psycopg
from dotenv import load_dotenv
from psycopg import sql
from psycopg.conninfo import conninfo_to_dict
from sqlalchemy.engine import make_url

ROOT = Path(__file__).resolve().parents[3]
load_dotenv(ROOT / ".env")
RECORD_PATH = ROOT / "data" / "fault_injections" / "incidents.jsonl"
MAX_DURATION_SECONDS = 120
LAB_ROWS = 50_000
MIN_CONNECTION_USAGE_PERCENT = 80
CONNECTION_SETUP_SECONDS = 30


def utc_now() -> str:
    return datetime.now(UTC).isoformat(timespec="milliseconds")


def connection_settings() -> tuple[str, dict[str, Any], dict[str, Any]]:
    configured_url = os.getenv("MAIN_DATABASE_URL")
    if configured_url:
        url = make_url(configured_url)
        metadata = {"host": url.host, "port": url.port, "database": url.database}
        conninfo = url.set(drivername="postgresql").render_as_string(hide_password=False)
        return conninfo, {"connect_timeout": 5}, metadata

    kwargs = {
        "host": os.getenv("POSTGRES_HOST", "localhost"),
        "port": int(os.getenv("POSTGRES_PORT", "5432")),
        "dbname": os.getenv("POSTGRES_DB", "postgres"),
        "user": os.getenv("POSTGRES_USER", "postgres"),
        "password": os.getenv("POSTGRES_PASSWORD", ""),
        "connect_timeout": 5,
    }
    metadata = {"host": kwargs["host"], "port": kwargs["port"], "database": kwargs["dbname"]}
    return "", kwargs, metadata


class FaultInjector:
    def __init__(self, record_path: Path = RECORD_PATH, *, connector=None, target=None):
        self.connector = connector
        if connector is None:
            self.conninfo, self.connect_kwargs, self.target = connection_settings()
        else:
            self.target = target
        self.record_path = record_path

    def connect(
        self, *, statement_seconds: int = 10, lock_seconds: int = 5, **kwargs: Any
    ) -> psycopg.Connection:
        if self.connector is None:
            original = conninfo_to_dict(self.conninfo).get("options", os.getenv("PGOPTIONS", ""))
        else:
            original = ""
        options = (
            f"{original} -c statement_timeout={statement_seconds}s"
            f" -c lock_timeout={lock_seconds}s"
            f" -c idle_in_transaction_session_timeout={MAX_DURATION_SECONDS + 30}s"
        ).strip()
        if self.connector is not None:
            return self.connector(options=options, **kwargs)
        return psycopg.connect(self.conninfo, options=options, **(self.connect_kwargs | kwargs))

    def hold(self, duration: int, symptoms: dict[str, Any]) -> None:
        time.sleep(duration)

    def run(self, scenario: str, parameters: dict[str, Any]) -> dict[str, Any]:
        incident_id = str(uuid.uuid4())
        record: dict[str, Any] = {
            "incident_id": incident_id,
            "scenario": scenario,
            "target": self.target,
            "parameters": parameters,
            "started_at": utc_now(),
            "status": "running",
        }
        started = time.monotonic()
        try:
            handler = getattr(self, f"inject_{scenario.replace('-', '_')}")
            record["symptoms"] = handler(incident_id, parameters)
            record["status"] = "completed"
        except KeyboardInterrupt:
            record["status"] = "interrupted"
            raise
        except Exception as exc:
            record["status"] = "failed"
            record["error"] = f"{type(exc).__name__}: {exc}"
            raise
        finally:
            record["finished_at"] = utc_now()
            record["duration_seconds"] = round(time.monotonic() - started, 3)
            self.record_path.parent.mkdir(parents=True, exist_ok=True)
            with self.record_path.open("a", encoding="utf-8") as records:
                records.write(json.dumps(record, sort_keys=True) + "\n")
            print(json.dumps(record, indent=2, sort_keys=True))
        return record

    @staticmethod
    def application_name(incident_id: str, suffix: str = "") -> str:
        return f"dbmedic-fault-{incident_id[:8]}{suffix}"[:63]

    @staticmethod
    def lab_schema() -> str:
        return f"dbmedic_fault_{uuid.uuid4().hex[:12]}"

    @staticmethod
    def populate_lab_table(conn: psycopg.Connection, schema: str, rows: int = LAB_ROWS) -> None:
        table = sql.Identifier(schema, "incident_rows")
        conn.execute(sql.SQL("CREATE SCHEMA {}").format(sql.Identifier(schema)))
        conn.execute(
            sql.SQL(
                "CREATE TABLE {} (id bigint PRIMARY KEY, lookup_key integer, payload text)"
            ).format(table)
        )
        conn.execute(
            sql.SQL(
                "INSERT INTO {} "
                "SELECT n, n %% 1000, repeat('x', 64) FROM generate_series(1, %s) AS n"
            ).format(table),
            (rows,),
        )

    def drop_lab_schema(self, schema: str, application_name: str) -> None:
        with self.connect(application_name=application_name, autocommit=True) as conn:
            conn.execute(sql.SQL("DROP SCHEMA IF EXISTS {} CASCADE").format(sql.Identifier(schema)))

    def inject_missing_index(self, incident_id: str, parameters: dict[str, Any]) -> dict[str, Any]:
        app = self.application_name(incident_id)
        schema = self.lab_schema()
        table = sql.Identifier(schema, "incident_rows")
        index = sql.Identifier(schema, "incident_rows_lookup_idx")
        explain = sql.SQL(
            "EXPLAIN (ANALYZE, BUFFERS, FORMAT JSON) SELECT * FROM {} WHERE lookup_key = %s"
        ).format(table)
        lookup = (parameters["lookup_key"],)
        with self.connect(application_name=app) as conn:
            try:
                self.populate_lab_table(conn, schema)
                conn.execute(sql.SQL("CREATE INDEX incident_rows_lookup_idx ON {} (lookup_key)").format(table))
                conn.execute(sql.SQL("ANALYZE {}").format(table))
                before = conn.execute(explain, lookup).fetchone()[0][0]
                conn.execute(sql.SQL("DROP INDEX {}").format(index))
                after = conn.execute(explain, lookup).fetchone()[0][0]
                if before["Plan"]["Node Type"] not in {"Index Scan", "Bitmap Heap Scan"}:
                    raise RuntimeError("Expected an indexed scan before removing the lookup index")
                if after["Plan"]["Node Type"] != "Seq Scan":
                    raise RuntimeError("Expected sequential scan after removing the lookup index")
                return {
                    "plan": after,
                    "baseline_plan": before,
                    "rows": LAB_ROWS,
                    "index_present": False,
                    "cleanup": "temporary schema rolled back",
                }
            finally:
                conn.rollback()

    def inject_lock_contention(self, incident_id: str, parameters: dict[str, Any]) -> dict[str, Any]:
        app = self.application_name(incident_id)
        schema = self.lab_schema()
        contender_app = self.application_name(incident_id, "-waiter")
        duration = parameters["duration_seconds"]
        started = Event()
        holder = None
        schema_created = False
        try:
            with self.connect(application_name=app) as setup:
                self.populate_lab_table(setup, schema)
                schema_created = True
            holder = self.connect(application_name=app, autocommit=True)
            holder.execute("BEGIN")
            holder.execute(
                sql.SQL("UPDATE {}.incident_rows SET payload = 'locked' WHERE id = 1").format(
                    sql.Identifier(schema)
                )
            )

            def wait_on_row() -> None:
                with self.connect(
                    application_name=contender_app,
                    statement_seconds=duration + 15,
                    lock_seconds=duration + 10,
                ) as waiter:
                    started.set()
                    try:
                        waiter.execute(
                            sql.SQL("UPDATE {}.incident_rows SET payload = 'waited' WHERE id = 1").format(
                                sql.Identifier(schema)
                            )
                        )
                    finally:
                        waiter.rollback()

            with ThreadPoolExecutor(max_workers=1) as executor:
                pending = executor.submit(wait_on_row)
                try:
                    if not started.wait(timeout=5):
                        raise TimeoutError("Lock contender did not start")
                    observed = False
                    deadline = time.monotonic() + 5
                    with self.connect(
                        application_name=app + "-observer",
                        autocommit=True,
                        statement_seconds=2,
                        connect_timeout=2,
                    ) as observer:
                        while time.monotonic() < deadline and not pending.done():
                            observed = observer.execute(
                                "SELECT EXISTS (SELECT 1 FROM pg_stat_activity "
                                "WHERE application_name = %s AND wait_event_type = 'Lock' "
                                "AND %s = ANY(pg_blocking_pids(pid)))",
                                (contender_app, holder.info.backend_pid),
                            ).fetchone()[0]
                            if observed:
                                break
                            time.sleep(0.1)
                    if not observed:
                        raise TimeoutError("PostgreSQL did not report the expected lock wait")
                    self.hold(duration, {"wait_event_type": "Lock", "waiter": contender_app,
                                         "holder_pid": holder.info.backend_pid})
                finally:
                    # Closing the session rolls back the transaction and releases the waiter.
                    holder.close()
                pending.result(timeout=15)
            return {
                "wait_event_type": "Lock",
                "waiter": contender_app,
                "cleanup": "temporary schema dropped; transactions rolled back",
            }
        finally:
            try:
                if holder is not None:
                    holder.close()
            finally:
                if schema_created:
                    self.drop_lab_schema(schema, app)

    def inject_long_transaction(self, incident_id: str, parameters: dict[str, Any]) -> dict[str, Any]:
        app = self.application_name(incident_id)
        duration = parameters["duration_seconds"]
        conn = self.connect(application_name=app, autocommit=True, statement_seconds=duration + 5)
        try:
            conn.execute("BEGIN")
            conn.execute("SELECT txid_current()")
            conn.execute("SELECT pg_sleep(%s)", (duration,))
            with self.connect(application_name=app + "-observer") as observer:
                activity = observer.execute(
                    "SELECT state, now() - xact_start AS transaction_age "
                    "FROM pg_stat_activity WHERE application_name = %s",
                    (app,),
                ).fetchone()
            if not activity:
                raise RuntimeError("Long transaction was not visible in pg_stat_activity")
            return {
                "state": activity[0],
                "transaction_age_seconds": activity[1].total_seconds(),
                "cleanup": "transaction rolled back",
            }
        finally:
            conn.close()

    def inject_connection_saturation(self, incident_id: str, parameters: dict[str, Any]) -> dict[str, Any]:
        app = self.application_name(incident_id)
        connections: list[psycopg.Connection] = []
        try:
            with self.connect(application_name=app + "-observer", autocommit=True) as observer:
                max_connections, reserved, current = observer.execute(
                    "SELECT current_setting('max_connections')::int, "
                    "current_setting('superuser_reserved_connections')::int + "
                    "COALESCE(NULLIF(current_setting('reserved_connections', true), '')::int, 0), "
                    "(SELECT count(*) FROM pg_stat_activity WHERE backend_type = 'client backend')"
                ).fetchone()
            client_slots = max_connections - reserved
            safety_slots = parameters["safety_slots"]
            capacity = client_slots - current - safety_slots
            requested = parameters["connections"]
            pressure_threshold = (client_slots * MIN_CONNECTION_USAGE_PERCENT + 99) // 100
            if requested > capacity:
                raise ValueError(
                    f"Requested {requested} connections; safe capacity is {max(0, capacity)} "
                    f"with {safety_slots} slots reserved"
                )
            if current - 1 >= pressure_threshold:
                raise ValueError("Client slot usage is already at the pressure threshold")
            if current - 1 + requested < pressure_threshold:
                raise ValueError(
                    f"Requested {requested} connections cannot reach "
                    f"{MIN_CONNECTION_USAGE_PERCENT}% client slot usage"
                )
            deadline = time.monotonic() + CONNECTION_SETUP_SECONDS
            for index in range(requested):
                remaining = int(deadline - time.monotonic())
                if remaining < 2:
                    raise TimeoutError("Timed out opening the test sessions")
                connections.append(
                    self.connect(
                        application_name=f"{app}-{index + 1}",
                        autocommit=True,
                        connect_timeout=min(5, remaining),
                    )
                )
            with self.connect(application_name=app + "-observer", autocommit=True) as observer:
                owned, total = observer.execute(
                    "SELECT count(*) FILTER (WHERE application_name LIKE %s), count(*) "
                    "FROM pg_stat_activity "
                    "WHERE backend_type = 'client backend' AND pid <> pg_backend_pid()",
                    (f"{app}-%",),
                ).fetchone()
            remaining_slots = client_slots - total
            if owned != requested or total < pressure_threshold or remaining_slots < safety_slots:
                raise RuntimeError("Observed session count or connection pressure is outside the expected range")
            symptoms = {
                "opened_connections": len(connections),
                "observed_connections": owned,
                "total_connections": total,
                "max_connections": max_connections,
                "client_slots": client_slots,
                "remaining_slots": remaining_slots,
                "minimum_usage_percent": MIN_CONNECTION_USAGE_PERCENT,
                "cleanup": "injected sessions closed",
            }
            self.hold(parameters["duration_seconds"], symptoms)
            return symptoms
        finally:
            for conn in connections:
                conn.close()


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Inject reversible PostgreSQL incidents")
    commands = parser.add_subparsers(dest="scenario", required=True)
    commands.add_parser("missing-index", help="Prove sequential scan without an index").add_argument(
        "--confirm-main-db", action="store_true", required=True
    )
    lock = commands.add_parser("lock-contention", help="Block one lab-table update behind another")
    long_tx = commands.add_parser("long-transaction", help="Hold a visible transaction open")
    saturation = commands.add_parser("connection-saturation", help="Hold a controlled number of sessions")
    for command in (lock, long_tx, saturation):
        command.add_argument("--duration-seconds", type=int, default=15)
        command.add_argument("--confirm-main-db", action="store_true", required=True)
    saturation.add_argument("--connections", type=int, required=True)
    saturation.add_argument("--safety-slots", type=int, default=5)
    return parser


def main() -> None:
    args = build_parser().parse_args()
    if (
        args.scenario in {"lock-contention", "long-transaction", "connection-saturation"}
        and not 1 <= args.duration_seconds <= MAX_DURATION_SECONDS
    ):
        raise SystemExit(f"--duration-seconds must be between 1 and {MAX_DURATION_SECONDS}")
    if args.scenario == "connection-saturation":
        if not 1 <= args.connections <= 90:
            raise SystemExit("--connections must be between 1 and 90")
        if not 0 <= args.safety_slots <= 50:
            raise SystemExit("--safety-slots must be between 0 and 50")

    parameters: dict[str, Any] = {}
    if args.scenario in {"lock-contention", "long-transaction", "connection-saturation"}:
        parameters["duration_seconds"] = args.duration_seconds
    if args.scenario == "missing-index":
        parameters = {"lookup_key": 42, "rows": LAB_ROWS}
    elif args.scenario == "connection-saturation":
        parameters.update({"connections": args.connections, "safety_slots": args.safety_slots})
    FaultInjector().run(args.scenario, parameters)


if __name__ == "__main__":
    main()

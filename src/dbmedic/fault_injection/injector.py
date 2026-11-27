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
from sqlalchemy.engine import make_url

ROOT = Path(__file__).resolve().parents[3]
load_dotenv(ROOT / ".env")
RECORD_PATH = ROOT / "data" / "fault_injections" / "incidents.jsonl"
MAX_DURATION_SECONDS = 120
LAB_ROWS = 50_000


def utc_now() -> str:
    return datetime.now(UTC).isoformat(timespec="milliseconds")


def connection_settings() -> tuple[str, dict[str, Any], dict[str, Any]]:
    configured_url = os.getenv("MAIN_DATABASE_URL")
    if configured_url:
        url = make_url(configured_url)
        metadata = {"host": url.host, "port": url.port, "database": url.database}
        conninfo = url.set(drivername="postgresql").render_as_string(hide_password=False)
        return conninfo, {}, metadata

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
    def __init__(self, record_path: Path = RECORD_PATH):
        self.conninfo, self.connect_kwargs, self.target = connection_settings()
        self.record_path = record_path

    def connect(self, **kwargs: Any) -> psycopg.Connection:
        if self.conninfo:
            return psycopg.connect(self.conninfo, **kwargs)
        return psycopg.connect(**(self.connect_kwargs | kwargs))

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

    def create_lab_table(self, schema: str, application_name: str) -> None:
        with self.connect(application_name=application_name, autocommit=True) as conn:
            conn.execute(sql.SQL("CREATE SCHEMA {}").format(sql.Identifier(schema)))
            conn.execute(
                sql.SQL(
                    "CREATE TABLE {}.incident_rows (id bigint PRIMARY KEY, lookup_key integer, payload text)"
                ).format(sql.Identifier(schema))
            )
            conn.execute(
                sql.SQL(
                    "INSERT INTO {}.incident_rows "
                    "SELECT n, n %% 1000, repeat('x', 64) FROM generate_series(1, %s) AS n"
                ).format(sql.Identifier(schema)),
                (LAB_ROWS,),
            )

    def drop_lab_schema(self, schema: str, application_name: str) -> None:
        with self.connect(application_name=application_name, autocommit=True) as conn:
            conn.execute(sql.SQL("DROP SCHEMA IF EXISTS {} CASCADE").format(sql.Identifier(schema)))

    def inject_missing_index(self, incident_id: str, parameters: dict[str, Any]) -> dict[str, Any]:
        app = self.application_name(incident_id)
        schema = self.lab_schema()
        try:
            self.create_lab_table(schema, app)
            with self.connect(application_name=app, autocommit=True) as conn:
                plan = conn.execute(
                    sql.SQL(
                        "EXPLAIN (ANALYZE, BUFFERS, FORMAT TEXT) "
                        "SELECT * FROM {}.incident_rows WHERE lookup_key = %s"
                    ).format(sql.Identifier(schema)),
                    (parameters["lookup_key"],),
                ).fetchall()
                conn.execute("SELECT pg_sleep(0.3)")
            plan_text = "\n".join(row[0] for row in plan)
            if "Seq Scan" not in plan_text:
                raise RuntimeError("Expected sequential scan for unindexed lookup")
            return {
                "plan": plan_text,
                "rows": LAB_ROWS,
                "index_present": False,
                "cleanup": "temporary schema dropped",
            }
        finally:
            self.drop_lab_schema(schema, app)

    def inject_lock_contention(self, incident_id: str, parameters: dict[str, Any]) -> dict[str, Any]:
        app = self.application_name(incident_id)
        schema = self.lab_schema()
        contender_app = self.application_name(incident_id, "-waiter")
        self.create_lab_table(schema, app)
        started = Event()
        holder = None
        try:
            holder = self.connect(application_name=app, autocommit=True)
            holder.execute("BEGIN")
            holder.execute(
                sql.SQL("UPDATE {}.incident_rows SET payload = 'locked' WHERE id = 1").format(
                    sql.Identifier(schema)
                )
            )

            def wait_on_row() -> None:
                with self.connect(application_name=contender_app) as waiter:
                    waiter.execute("SELECT set_config('lock_timeout', %s, false)", (f"{parameters['duration_seconds'] + 5}s",))
                    waiter.execute(
                        "SELECT set_config('statement_timeout', %s, false)",
                        (f"{parameters['duration_seconds'] + 10}s",),
                    )
                    started.set()
                    waiter.execute(
                        sql.SQL("UPDATE {}.incident_rows SET payload = 'waited' WHERE id = 1").format(
                            sql.Identifier(schema)
                        )
                    )

            with ThreadPoolExecutor(max_workers=1) as executor:
                pending = executor.submit(wait_on_row)
                try:
                    if not started.wait(timeout=5):
                        raise TimeoutError("Lock contender did not start")
                    observed = False
                    deadline = time.monotonic() + 5
                    while time.monotonic() < deadline and not pending.done():
                        with self.connect(application_name=app + "-observer") as observer:
                            observed = observer.execute(
                                "SELECT EXISTS (SELECT 1 FROM pg_stat_activity "
                                "WHERE application_name = %s AND wait_event_type = 'Lock')",
                                (contender_app,),
                            ).fetchone()[0]
                        if observed:
                            break
                        time.sleep(0.1)
                    if not observed:
                        raise TimeoutError("PostgreSQL did not report the expected lock wait")
                    time.sleep(parameters["duration_seconds"])
                finally:
                    holder.rollback()
                    holder.close()
                pending.result(timeout=15)
            return {
                "wait_event_type": "Lock",
                "waiter": contender_app,
                "cleanup": "temporary schema dropped; transactions rolled back",
            }
        finally:
            if holder is not None and not holder.closed:
                holder.rollback()
                holder.close()
            self.drop_lab_schema(schema, app)

    def inject_long_transaction(self, incident_id: str, parameters: dict[str, Any]) -> dict[str, Any]:
        app = self.application_name(incident_id)
        conn = self.connect(application_name=app, autocommit=True)
        try:
            conn.execute("BEGIN")
            conn.execute("SELECT txid_current()")
            conn.execute("SELECT pg_sleep(%s)", (parameters["duration_seconds"],))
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
            conn.rollback()
            conn.close()

    def inject_connection_saturation(self, incident_id: str, parameters: dict[str, Any]) -> dict[str, Any]:
        app = self.application_name(incident_id)
        connections: list[psycopg.Connection] = []
        try:
            with self.connect(application_name=app + "-observer") as observer:
                max_connections, reserved, current = observer.execute(
                    "SELECT current_setting('max_connections')::int, "
                    "current_setting('superuser_reserved_connections')::int + "
                    "COALESCE(NULLIF(current_setting('reserved_connections', true), '')::int, 0), "
                    "(SELECT count(*) FROM pg_stat_activity)"
                ).fetchone()
            capacity = max_connections - reserved - current - parameters["safety_slots"]
            requested = parameters["connections"]
            if requested > capacity:
                raise ValueError(
                    f"Requested {requested} connections; safe capacity is {max(0, capacity)} "
                    f"with {parameters['safety_slots']} slots reserved"
                )
            for index in range(requested):
                conn = self.connect(
                    application_name=f"{app}-{index + 1}",
                    autocommit=True,
                    connect_timeout=5,
                )
                conn.execute("SELECT 1")
                connections.append(conn)
            with self.connect(application_name=app + "-observer") as observer:
                owned = observer.execute(
                    "SELECT count(*) FROM pg_stat_activity "
                    "WHERE application_name LIKE %s AND application_name <> %s",
                    (f"{app}-%", app + "-observer"),
                ).fetchone()[0]
                total = observer.execute("SELECT count(*) FROM pg_stat_activity").fetchone()[0]
            time.sleep(parameters["duration_seconds"])
            return {
                "opened_connections": len(connections),
                "observed_connections": owned,
                "total_connections": total,
                "max_connections": max_connections,
                "remaining_slots": max_connections - total,
                "cleanup": "injected sessions closed",
            }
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

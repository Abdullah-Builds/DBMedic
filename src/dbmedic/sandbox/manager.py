
"""Operate snapshots on the local DBMedic Compose sandbox."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import subprocess
import tempfile
import uuid

from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path

import portalocker
from dotenv import load_dotenv
from psycopg import sql


ROOT = Path(__file__).resolve().parents[3]
COMPOSE_DIR = ROOT / "docker/postgres"

WORKING_DB = "dbmedic_sandbox"
ADMIN = "dbmedic_sandbox_admin"
EXPERIMENT_ROLE = "dbmedic_experiment"
SNAPSHOT_ROLE = "dbmedic_snapshot"

MAIN = "postgres"
SANDBOX = "postgres-sandbox"

SERVER_TIMEOUT = 300

UNSUPPORTED = re.compile(
    r"^\d+; \d+ \d+ (?:EXTENSION|FOREIGN DATA WRAPPER|FOREIGN SERVER|SERVER|FOREIGN TABLE|SUBSCRIPTION|EVENT TRIGGER) ",
    re.MULTILINE,
)


def now() -> str:
    return datetime.now(UTC).isoformat()


def checksum(path: Path) -> str:
    with path.open("rb") as file:
        return hashlib.file_digest(file, "sha256").hexdigest()


class Sandbox:

    def __init__(self, project: str, state_dir: Path):
        self.compose = [
            "docker",
            "compose",
            "--env-file",
            str(ROOT / ".env"),
            "-p",
            project,
            "-f",
            str(COMPOSE_DIR / "docker-compose.yml"),
            "-f",
            str(COMPOSE_DIR / "docker-compose.sandbox.yml"),
        ]

        self.state_dir = state_dir / project
        self.snapshots = self.state_dir / "snapshots"

    @contextmanager
    def exclusive(self):
        """Acquire an exclusive cross-platform sandbox lock."""

        self.snapshots.mkdir(
            parents=True,
            mode=0o700,
            exist_ok=True,
        )

        # Unix permissions are not equivalent on Windows.
        if os.name != "nt":
            self.state_dir.chmod(0o700)

        lock_path = self.state_dir / "operation.lock"

        try:
            with portalocker.Lock(
                str(lock_path),
                mode="a",
                timeout=0,
            ):
                yield

        except portalocker.exceptions.LockException as exc:
            raise RuntimeError(
                "Another DBMedic sandbox operation is already running."
            ) from exc

    def execute(
        self,
        service,
        *args,
        stdin=None,
        stdout=subprocess.PIPE,
        timeout=SERVER_TIMEOUT,
    ):
        return subprocess.run(
            [
                *self.compose,
                "exec",
                "-T",
                service,
                *args,
            ],
            stdin=stdin,
            stdout=stdout,
            check=True,
            timeout=timeout,
        ).stdout

    def sql(self, query, database="postgres"):
        return self.execute(
            SANDBOX,
            "psql",
            "-h",
            "/var/run/postgresql",
            "-XAtq",
            "-v",
            "ON_ERROR_STOP=1",
            "-U",
            ADMIN,
            "-d",
            database,
            "-c",
            query,
            timeout=20,
        ).decode().strip()

    def assert_sandbox(self):
        actual = self.execute(
            SANDBOX,
            "sh",
            "-ec",
            'LC_ALL=C pg_controldata "$PGDATA"',
            timeout=15,
        ).decode()

        match = re.search(
            r"^Database system identifier:\s*(\d+)$",
            actual,
            re.MULTILINE,
        )

        identity = self.sql(
            "SELECT c.system_identifier::text FROM pg_control_system() c "
            "JOIN dbmedic_control.identity i "
            "ON i.cluster_id = c.system_identifier::text "
            "WHERE current_user = 'dbmedic_sandbox_admin'"
        )

        if not match or identity != match[1]:
            raise RuntimeError(
                "Sandbox cluster identity could not be verified"
            )

        return identity

    def archive_listing(self, archive):
        with archive.open("rb") as data:
            return self.execute(
                SANDBOX,
                "pg_restore",
                "--list",
                stdin=data,
            ).decode()

    def capture(self):
        self.assert_sandbox()

        snapshot_id = uuid.uuid4().hex
        started = now()

        with tempfile.TemporaryDirectory(
            dir=self.snapshots
        ) as directory:

            temporary = Path(directory)
            archive = temporary / "database.dump"

            with archive.open("wb") as output:
                self.execute(
                    MAIN,
                    "sh",
                    "-ec",
                    'exec pg_dump -h /var/run/postgresql '
                    '--format=custom --lock-wait-timeout=5s '
                    '--username=dbmedic_snapshot '
                    '--dbname="$POSTGRES_DB"',
                    stdout=output,
                )

            listing = self.archive_listing(archive)

            if UNSUPPORTED.search(listing):
                raise ValueError(
                    "Snapshot contains an unsupported extension "
                    "or external database object"
                )

            database = self.execute(
                MAIN,
                "sh",
                "-ec",
                'printf "%s" "$POSTGRES_DB"',
            ).decode()

            if not database:
                raise ValueError(
                    "Main PostgreSQL database name is missing"
                )

            manifest = {
                "snapshot_id": snapshot_id,
                "source_database": database,
                "started_at": started,
                "finished_at": now(),
                "sha256": checksum(archive),
                "source_version": self.execute(
                    MAIN,
                    "postgres",
                    "--version",
                ).decode().strip(),
            }

            (
                temporary / "manifest.json"
            ).write_text(
                json.dumps(manifest),
                encoding="utf-8",
            )

            temporary.rename(
                self.snapshots / snapshot_id
            )

        return manifest

    def snapshot(self, snapshot_id):
        if not re.fullmatch(r"[0-9a-f]{32}", snapshot_id):
            raise ValueError("Invalid snapshot ID")

        directory = self.snapshots / snapshot_id

        manifest = json.loads(
            (directory / "manifest.json").read_text(
                encoding="utf-8"
            )
        )

        archive = directory / "database.dump"

        if (
            manifest["snapshot_id"] != snapshot_id
            or manifest["sha256"] != checksum(archive)
        ):
            raise ValueError(
                "Snapshot checksum or identity mismatch"
            )

        if UNSUPPORTED.search(
            self.archive_listing(archive)
        ):
            raise ValueError(
                "Snapshot contains unsupported objects"
            )

        return archive, manifest

    def baseline(self):
        value = self.sql(
            "SELECT shobj_description(oid, 'pg_database') "
            "FROM pg_database "
            "WHERE datname = 'dbmedic_sandbox'"
        )

        if not re.fullmatch(r"[0-9a-f]{32}", value):
            raise ValueError(
                "Restore a snapshot before resetting or replaying"
            )

        return value

    def restore(self, snapshot_id):
        self.assert_sandbox()

        archive, manifest = self.snapshot(snapshot_id)

        leftovers = self.sql(
            "SELECT datname FROM pg_database "
            "WHERE datname ~ "
            "'^sandbox_(stage|previous)_[0-9a-f]{32}$'"
        ).splitlines()

        for name in leftovers:
            if re.fullmatch(
                r"sandbox_(stage|previous)_[0-9a-f]{32}",
                name,
            ):
                self.sql(
                    f"DROP DATABASE IF EXISTS {name} WITH (FORCE)"
                )

        staged = "sandbox_stage_" + uuid.uuid4().hex
        previous = "sandbox_previous_" + uuid.uuid4().hex

        self.sql(
            f"CREATE DATABASE {staged} "
            f"OWNER {EXPERIMENT_ROLE} TEMPLATE template0"
        )

        try:
            with archive.open("rb") as data:
                self.execute(
                    SANDBOX,
                    "pg_restore",
                    "-h",
                    "/var/run/postgresql",
                    "-U",
                    ADMIN,
                    "--role",
                    EXPERIMENT_ROLE,
                    "--no-owner",
                    "--no-acl",
                    "--no-tablespaces",
                    "--single-transaction",
                    "--exit-on-error",
                    "-d",
                    staged,
                    stdin=data,
                )

            self.sql(
                "GRANT EXECUTE ON FUNCTION "
                "pg_control_system() TO dbmedic_experiment",
                database=staged,
            )

            self.sql(
                "ANALYZE",
                database=staged,
            )

            # Database names and selected snapshot change in one transaction.
            promote = sql.SQL("""
                BEGIN;

                SELECT pg_terminate_backend(pid, 5000)
                FROM pg_stat_activity
                WHERE datname = {working_name}
                  AND pid <> pg_backend_pid();

                ALTER DATABASE {working_db}
                RENAME TO {previous};

                ALTER DATABASE {staged}
                RENAME TO {working_db};

                COMMENT ON DATABASE {working_db}
                IS {snapshot};

                COMMIT;
            """).format(
                working_name=sql.Literal(WORKING_DB),
                working_db=sql.Identifier(WORKING_DB),
                previous=sql.Identifier(previous),
                staged=sql.Identifier(staged),
                snapshot=sql.Literal(snapshot_id),
            )

            self.sql(promote.as_string())

        finally:
            self.sql(
                f"DROP DATABASE IF EXISTS {staged} WITH (FORCE)"
            )

        self.sql(
            f"DROP DATABASE IF EXISTS {previous} WITH (FORCE)"
        )

        return manifest | {
            "database": WORKING_DB,
            "ready": True,
        }


def main():
    load_dotenv(ROOT / ".env")

    parser = argparse.ArgumentParser(
        description=__doc__
    )

    parser.add_argument(
        "--project",
        default=os.getenv(
            "COMPOSE_PROJECT_NAME",
            "postgres",
        ),
    )

    parser.add_argument(
        "--state-dir",
        type=Path,
        default=ROOT / "data/sandbox",
    )

    commands = parser.add_subparsers(
        dest="command",
        required=True,
    )

    commands.add_parser("capture")

    commands.add_parser(
        "restore"
    ).add_argument(
        "--snapshot",
        required=True,
    )

    commands.add_parser("reset")

    replay_command = commands.add_parser("replay")

    replay_command.add_argument(
        "--incident-id",
        required=True,
    )

    replay_command.add_argument(
        "--duration-seconds",
        type=int,
    )

    replay_command.add_argument(
        "--records",
        type=Path,
        default=ROOT / "data/fault_injections/incidents.jsonl",
    )

    verify_command = commands.add_parser("verify")
    verify_command.add_argument("--incident-id", required=True)
    verify_command.add_argument("--recommendation", type=Path, required=True)
    verify_command.add_argument("--approved", action="store_true", required=True)

    commands.add_parser("status")
    commands.add_parser("stop")

    args = parser.parse_args()

    if not re.fullmatch(
        r"[a-z0-9][a-z0-9_-]*",
        args.project,
    ):
        parser.error("Invalid Compose project name")

    sandbox = Sandbox(
        args.project,
        args.state_dir,
    )

    try:
        from .replay import Replay, replay_status

        if args.command in {"status", "stop"}:
            print(
                json.dumps(
                    replay_status(
                        sandbox.state_dir,
                        stop=args.command == "stop",
                    )
                )
            )
            return

        with sandbox.exclusive():

            if args.command == "capture":
                result = sandbox.capture()

            elif args.command == "restore":
                result = sandbox.restore(args.snapshot)

            elif args.command == "replay":
                result = Replay(sandbox).run(
                    args.records,
                    args.incident_id,
                    args.duration_seconds,
                )

            elif args.command == "verify":
                from ..verification.validator import verify_remediation

                result = verify_remediation(
                    sandbox,
                    ROOT / "data/fault_injections/incidents.jsonl",
                    args.incident_id,
                    args.recommendation,
                )
                if not result["success"]:
                    print(json.dumps(result, indent=2))
                    raise SystemExit(1)

            else:
                sandbox.assert_sandbox()
                result = sandbox.restore(
                    sandbox.baseline()
                )

    except KeyboardInterrupt:
        parser.exit(
            130,
            "Sandbox operation interrupted\n",
        )

    except (
        OSError,
        ValueError,
        RuntimeError,
        subprocess.SubprocessError,
    ) as exc:
        parser.exit(
            1,
            f"Sandbox operation failed: {exc}\n",
        )

    print(json.dumps(result))


if __name__ == "__main__":
    main()

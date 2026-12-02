"""Deterministic read-only lookup probe for the index deployment demo."""

from dataclasses import dataclass
from math import ceil
from time import monotonic, perf_counter

import psycopg
from psycopg import sql


@dataclass(frozen=True)
class LookupSample:
    p95_ms: float
    samples: int
    matched_rows: int


def sample_lookup(
    dsn: str, *, cluster_id: str, database: str, role: str,
    schema: str, table: str, column: str, value: str | int,
    samples: int = 20,
) -> LookupSample:
    """Time the same parameterized lookup, including network and result transfer."""
    if not 20 <= samples <= 100:
        raise ValueError("Lookup requires between 20 and 100 samples")
    statement = sql.SQL("SELECT count(*) FROM {} WHERE {} = %s").format(
        sql.Identifier(schema, table), sql.Identifier(column)
    )
    latencies = []
    deadline = monotonic() + 20
    with psycopg.connect(dsn, connect_timeout=5, options="-c search_path=pg_catalog") as conn:
        conn.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
        conn.execute("SET LOCAL statement_timeout = '1s'")
        conn.execute("SET LOCAL lock_timeout = '500ms'")
        identity = conn.execute(
            "SELECT system_identifier::text, current_database(), current_user FROM pg_control_system()"
        ).fetchone()
        if identity != (cluster_id, database, role):
            raise ValueError("Lookup is connected to the wrong PostgreSQL target or role")
        expected = conn.execute(statement, (value,)).fetchone()[0]
        for _ in range(samples):
            if monotonic() >= deadline:
                raise TimeoutError("Lookup sampling deadline reached")
            started = perf_counter()
            result = conn.execute(statement, (value,)).fetchone()[0]
            latencies.append((perf_counter() - started) * 1000)
            if result != expected:
                raise ValueError("Lookup results changed during sampling")
    return LookupSample(sorted(latencies)[ceil(samples * 0.95) - 1], samples, expected)

"""Run configurable PostgreSQL workloads against the Olist dataset."""

from __future__ import annotations

import argparse
import json
import math
import os
import random
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from uuid import uuid4

from dotenv import load_dotenv
from psycopg import sql
from sqlalchemy import create_engine, text
from sqlalchemy.engine import URL, Engine, make_url
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.sql.elements import TextClause

ROOT = Path(__file__).resolve().parents[3]
load_dotenv(ROOT / ".env")

QUERY_TYPES = (
    "customer-order-history",
    "product-analytics",
    "seller-analytics",
    "payment-analytics",
    "order-join",
    "database-read",
    "database-write",
)


def database_url() -> str | URL:
    configured_url = os.getenv("MAIN_DATABASE_URL")
    if configured_url:
        return configured_url
    return URL.create(
        "postgresql+psycopg",
        username=os.getenv("POSTGRES_USER", "postgres"),
        password=os.getenv("POSTGRES_PASSWORD", ""),
        host=os.getenv("POSTGRES_HOST", "localhost"),
        port=int(os.getenv("POSTGRES_PORT", "5432")),
        database=os.getenv("POSTGRES_DB", "postgres"),
    )


def qualified_tables() -> dict[str, sql.Identifier]:
    schema = os.getenv("DB_SCHEMA", "public")
    return {
        name: sql.Identifier(schema, name)
        for name in (
            "olist_customers_dataset",
            "olist_order_items_dataset",
            "olist_order_payments_dataset",
            "olist_orders_dataset",
            "olist_products_dataset",
            "olist_sellers_dataset",
        )
    }


def query_with_identifiers(statement: str, **identifiers: sql.Identifier) -> TextClause:
    return text(sql.SQL(statement).format(**identifiers).as_string())


def load_sample_ids(
    engine: Engine, tables: dict[str, sql.Identifier], choices: tuple[str, ...]
) -> dict[str, list[str]]:
    sources = {}
    if "customer-order-history" in choices:
        sources["customer_unique_id"] = "olist_customers_dataset"
    if "order-join" in choices or "database-write" in choices:
        sources["order_id"] = "olist_orders_dataset"
    if not sources:
        return {}
    samples = {}
    with engine.connect() as connection:
        for column, table in sources.items():
            samples[column] = connection.execute(
                query_with_identifiers(
                    "SELECT {column} FROM {table} WHERE {column} IS NOT NULL LIMIT 1000",
                    column=sql.Identifier(column),
                    table=tables[table],
                )
            ).scalars().all()
            if not samples[column]:
                raise RuntimeError(f"No usable {column} values in {table}")
    return samples


def execute_query(
    engine: Engine,
    tables: dict[str, sql.Identifier],
    samples: dict[str, list[str]],
    query_type: str,
    rng: random.Random,
) -> None:
    orders = tables["olist_orders_dataset"]
    items = tables["olist_order_items_dataset"]
    customers = tables["olist_customers_dataset"]
    products = tables["olist_products_dataset"]
    sellers = tables["olist_sellers_dataset"]
    payments = tables["olist_order_payments_dataset"]

    with engine.begin() as connection:
        if query_type == "customer-order-history":
            connection.execute(
                query_with_identifiers(
                    "SELECT o.order_id, o.order_purchase_timestamp, o.order_status, "
                    "i.product_id, i.price, p.payment_type, p.payment_value "
                    "FROM {orders} o JOIN {customers} c USING (customer_id) "
                    "LEFT JOIN {items} i USING (order_id) "
                    "LEFT JOIN {payments} p USING (order_id) "
                    "WHERE c.customer_unique_id = :customer_unique_id "
                    "ORDER BY o.order_purchase_timestamp DESC LIMIT 50",
                    orders=orders,
                    customers=customers,
                    items=items,
                    payments=payments,
                ),
                {"customer_unique_id": rng.choice(samples["customer_unique_id"])},
            )
        elif query_type == "product-analytics":
            connection.execute(
                query_with_identifiers(
                    "SELECT p.product_category_name, COUNT(*) AS units_sold, "
                    "SUM(i.price) AS revenue FROM {items} i "
                    "JOIN {products} p USING (product_id) "
                    "GROUP BY p.product_category_name "
                    "ORDER BY revenue DESC NULLS LAST LIMIT 20",
                    items=items,
                    products=products,
                )
            )
        elif query_type == "seller-analytics":
            connection.execute(
                query_with_identifiers(
                    "SELECT s.seller_state, COUNT(DISTINCT s.seller_id) AS sellers, "
                    "COUNT(*) AS items_sold, SUM(i.price + i.freight_value) AS revenue "
                    "FROM {sellers} s JOIN {items} i USING (seller_id) "
                    "JOIN {orders} o USING (order_id) WHERE o.order_status = :status "
                    "GROUP BY s.seller_state ORDER BY revenue DESC LIMIT 20",
                    sellers=sellers,
                    items=items,
                    orders=orders,
                ),
                {"status": "delivered"},
            )
        elif query_type == "payment-analytics":
            connection.execute(
                query_with_identifiers(
                    "SELECT payment_type, payment_installments, COUNT(*) AS payment_count, "
                    "SUM(payment_value) AS total_value, AVG(payment_value) AS average_value "
                    "FROM {payments} GROUP BY payment_type, payment_installments "
                    "ORDER BY total_value DESC NULLS LAST LIMIT 30",
                    payments=payments,
                )
            )
        elif query_type == "order-join":
            connection.execute(
                query_with_identifiers(
                    "SELECT o.order_id, o.order_status, c.customer_state, i.product_id, "
                    "i.seller_id, p.product_category_name, i.price, pay.payment_type, pay.payment_value "
                    "FROM {orders} o JOIN {customers} c USING (customer_id) "
                    "LEFT JOIN {items} i USING (order_id) "
                    "LEFT JOIN {products} p USING (product_id) "
                    "LEFT JOIN {payments} pay USING (order_id) "
                    "WHERE o.order_id = :order_id LIMIT 100",
                    orders=orders,
                    customers=customers,
                    items=items,
                    products=products,
                    payments=payments,
                ),
                {"order_id": rng.choice(samples["order_id"])},
            )
        elif query_type == "database-read":
            connection.execute(
                query_with_identifiers(
                    "SELECT order_status, COUNT(*) AS order_count, "
                    "MIN(order_purchase_timestamp) AS first_order, "
                    "MAX(order_purchase_timestamp) AS last_order "
                    "FROM {orders} GROUP BY order_status ORDER BY order_count DESC",
                    orders=orders,
                )
            )
        elif query_type == "database-write":
            connection.execute(
                text(
                    "CREATE TEMP TABLE IF NOT EXISTS dbmedic_workload_writes "
                    "(event_id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY, "
                    "order_id text NOT NULL, amount numeric NOT NULL, "
                    "written_at timestamptz NOT NULL DEFAULT now())"
                )
            )
            event_id = connection.execute(
                text(
                    "INSERT INTO dbmedic_workload_writes (order_id, amount) "
                    "VALUES (:order_id, :amount) RETURNING event_id"
                ),
                {"order_id": rng.choice(samples["order_id"]), "amount": round(rng.uniform(10, 500), 2)},
            ).scalar_one()
            connection.execute(
                text("UPDATE dbmedic_workload_writes SET amount = amount + 1 WHERE event_id = :event_id"),
                {"event_id": event_id},
            )
            connection.execute(
                text("DELETE FROM dbmedic_workload_writes WHERE event_id = :event_id"),
                {"event_id": event_id},
            )
        else:
            raise ValueError(f"Unknown query type: {query_type}")


def run_workload(
    query_type: str = "all",
    concurrency: int = 4,
    rate: float = 10,
    duration_seconds: int = 60,
    output_path: Path | None = None,
    database: str | URL | None = None,
    statement_timeout_seconds: int = 10,
) -> dict[str, Any]:
    if query_type != "all" and query_type not in QUERY_TYPES:
        raise ValueError(f"query_type must be 'all' or one of {', '.join(QUERY_TYPES)}")
    if not 1 <= concurrency <= 100 or not math.isfinite(rate) or rate <= 0 or duration_seconds < 1:
        raise ValueError("concurrency must be 1-100; rate and duration must be positive")
    if not 1 <= statement_timeout_seconds <= 2_147_483:
        raise ValueError("statement timeout must be between 1 and 2147483 seconds")

    run_id = f"{datetime.now(UTC):%Y%m%dT%H%M%SZ}-{uuid4().hex[:12]}"
    output_path = output_path or ROOT / "data" / "workload_runs" / f"workload-{run_id}.jsonl"
    output_path.parent.mkdir(parents=True, exist_ok=True)
    url = make_url(database or database_url())
    if url.drivername == "postgresql":
        url = url.set(drivername="postgresql+psycopg")
    pg_options = url.query.get("options", os.getenv("PGOPTIONS", ""))
    engine = create_engine(
        url,
        pool_size=concurrency,
        max_overflow=0,
        pool_pre_ping=True,
        connect_args={
            "connect_timeout": 5,
            "options": f"{pg_options} -c statement_timeout={statement_timeout_seconds}s".strip(),
            "application_name": f"dbmedic-workload-{run_id}",
        },
    )
    try:
        tables = qualified_tables()
        choices = QUERY_TYPES if query_type == "all" else (query_type,)
        samples = load_sample_ids(engine, tables, choices)
        record_lock = threading.Lock()
        stopped = threading.Event()
        latencies: list[float] = []
        error_count = 0
        worker_interval = concurrency / rate

        def wait_for_slot(delay: float) -> None:
            stopped.wait(max(0, min(delay, stop_at - time.monotonic())))

        def worker(worker_id: int) -> None:
            nonlocal error_count
            rng = random.Random(worker_id + time.time_ns())
            wait_for_slot(worker_id / rate)
            while not stopped.is_set() and time.monotonic() < stop_at:
                started = time.monotonic()
                started_at = datetime.now(UTC).isoformat()
                selected = rng.choice(choices)
                error = None
                try:
                    execute_query(engine, tables, samples, selected, rng)
                except SQLAlchemyError as exc:
                    original = getattr(exc, "orig", None)
                    error = type(exc).__name__
                    if sqlstate := getattr(original, "sqlstate", None):
                        error = f"{error} (SQLSTATE {sqlstate})"
                elapsed_ms = round((time.monotonic() - started) * 1000, 3)
                record = {
                    "timestamp": started_at,
                    "worker_id": worker_id,
                    "query_type": selected,
                    "latency_ms": elapsed_ms,
                    "success": error is None,
                    "error": error,
                }
                with record_lock:
                    output.write(json.dumps(record, sort_keys=True) + "\n")
                    output.flush()
                    latencies.append(elapsed_ms)
                    error_count += error is not None
                wait_for_slot(worker_interval - (time.monotonic() - started))

        with output_path.open("x", encoding="utf-8") as output:
            wall_started = time.monotonic()
            stop_at = wall_started + duration_seconds
            with ThreadPoolExecutor(max_workers=concurrency) as executor:
                futures = [executor.submit(worker, worker_id) for worker_id in range(concurrency)]
                try:
                    for future in as_completed(futures):
                        future.result()
                finally:
                    stopped.set()
            elapsed = time.monotonic() - wall_started
    finally:
        engine.dispose()

    latencies.sort()
    return {
        "query_type": query_type,
        "concurrency": concurrency,
        "target_rate_qps": rate,
        "duration_seconds": round(elapsed, 3),
        "queries": len(latencies),
        "actual_rate_qps": round(len(latencies) / elapsed, 3) if elapsed else 0,
        "errors": error_count,
        "average_latency_ms": round(sum(latencies) / len(latencies), 3) if latencies else None,
        "p95_latency_ms": latencies[min(len(latencies) - 1, math.ceil(len(latencies) * 0.95) - 1)] if latencies else None,
        "records_file": str(output_path),
    }


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Generate configurable PostgreSQL workloads from Olist data")
    parser.add_argument("--query", choices=("all", *QUERY_TYPES), default="all")
    parser.add_argument("--concurrency", type=int, default=4, help="Maximum simultaneous workers")
    parser.add_argument("--rate", type=float, default=10, help="Target aggregate query starts per second")
    parser.add_argument("--duration-seconds", type=int, default=60, help="Time window for starting queries")
    parser.add_argument("--statement-timeout-seconds", type=int, default=10, help="PostgreSQL timeout per statement")
    parser.add_argument("--output", type=Path, help="Path for a new JSONL query record file")
    return parser


def main() -> None:
    args = build_parser().parse_args()
    result = run_workload(
        query_type=args.query,
        concurrency=args.concurrency,
        rate=args.rate,
        duration_seconds=args.duration_seconds,
        output_path=args.output,
        statement_timeout_seconds=args.statement_timeout_seconds,
    )
    print(json.dumps(result, indent=2))
    if result["queries"] == result["errors"]:
        raise SystemExit(1)


if __name__ == "__main__":
    main()

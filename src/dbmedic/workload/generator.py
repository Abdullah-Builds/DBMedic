"""Run configurable PostgreSQL workloads against the Olist dataset."""

from __future__ import annotations

import argparse
import json
import math
import os
import random
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from dotenv import load_dotenv
from sqlalchemy import create_engine, text
from sqlalchemy.engine import URL, Engine
from sqlalchemy.exc import SQLAlchemyError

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


def qualified_tables(engine: Engine) -> dict[str, str]:
    preparer = engine.dialect.identifier_preparer
    schema = preparer.quote_schema(os.getenv("DB_SCHEMA", "public"))
    return {
        name: f"{schema}.{preparer.quote(name)}"
        for name in (
            "olist_customers_dataset",
            "olist_order_items_dataset",
            "olist_order_payments_dataset",
            "olist_orders_dataset",
            "olist_products_dataset",
            "olist_sellers_dataset",
        )
    }


def load_sample_ids(engine: Engine, tables: dict[str, str]) -> dict[str, list[str]]:
    sources = {
        "customer_id": ("olist_customers_dataset", "customer_id"),
        "order_id": ("olist_orders_dataset", "order_id"),
    }
    samples = {}
    with engine.connect() as connection:
        for key, (table, column) in sources.items():
            samples[key] = connection.execute(
                text(f"SELECT {column} FROM {tables[table]} LIMIT 1000")
            ).scalars().all()
    if not samples["customer_id"] or not samples["order_id"]:
        raise RuntimeError("Olist customers or orders table is empty")
    return samples


def execute_query(
    engine: Engine,
    tables: dict[str, str],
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
                text(
                    f"SELECT o.order_id, o.order_purchase_timestamp, o.order_status, "
                    f"i.product_id, i.price, p.payment_type, p.payment_value "
                    f"FROM {orders} o LEFT JOIN {items} i USING (order_id) "
                    f"LEFT JOIN {payments} p USING (order_id) "
                    "WHERE o.customer_id = :customer_id "
                    "ORDER BY o.order_purchase_timestamp DESC LIMIT 50"
                ),
                {"customer_id": rng.choice(samples["customer_id"])},
            )
        elif query_type == "product-analytics":
            connection.execute(
                text(
                    f"SELECT p.product_category_name, COUNT(*) AS units_sold, "
                    f"SUM(i.price) AS revenue FROM {items} i "
                    f"JOIN {products} p USING (product_id) "
                    "GROUP BY p.product_category_name "
                    "ORDER BY revenue DESC NULLS LAST LIMIT 20"
                )
            )
        elif query_type == "seller-analytics":
            connection.execute(
                text(
                    f"SELECT s.seller_state, COUNT(DISTINCT s.seller_id) AS sellers, "
                    f"COUNT(*) AS items_sold, SUM(i.price + i.freight_value) AS revenue "
                    f"FROM {sellers} s JOIN {items} i USING (seller_id) "
                    f"JOIN {orders} o USING (order_id) WHERE o.order_status = :status "
                    "GROUP BY s.seller_state ORDER BY revenue DESC LIMIT 20"
                ),
                {"status": "delivered"},
            )
        elif query_type == "payment-analytics":
            connection.execute(
                text(
                    f"SELECT payment_type, payment_installments, COUNT(*) AS payment_count, "
                    f"SUM(payment_value) AS total_value, AVG(payment_value) AS average_value "
                    f"FROM {payments} GROUP BY payment_type, payment_installments "
                    "ORDER BY total_value DESC NULLS LAST LIMIT 30"
                )
            )
        elif query_type == "order-join":
            connection.execute(
                text(
                    f"SELECT o.order_id, o.order_status, c.customer_state, i.product_id, "
                    f"i.seller_id, p.product_category_name, i.price, pay.payment_type, pay.payment_value "
                    f"FROM {orders} o JOIN {customers} c USING (customer_id) "
                    f"LEFT JOIN {items} i USING (order_id) "
                    f"LEFT JOIN {products} p USING (product_id) "
                    f"LEFT JOIN {payments} pay USING (order_id) "
                    "WHERE o.order_id = :order_id LIMIT 100"
                ),
                {"order_id": rng.choice(samples["order_id"])},
            )
        elif query_type == "database-read":
            connection.execute(
                text(
                    f"SELECT order_status, COUNT(*) AS order_count, "
                    f"MIN(order_purchase_timestamp) AS first_order, "
                    f"MAX(order_purchase_timestamp) AS last_order "
                    f"FROM {orders} GROUP BY order_status ORDER BY order_count DESC"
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
) -> dict[str, Any]:
    if query_type != "all" and query_type not in QUERY_TYPES:
        raise ValueError(f"query_type must be 'all' or one of {', '.join(QUERY_TYPES)}")
    if not 1 <= concurrency <= 100 or not math.isfinite(rate) or rate <= 0 or duration_seconds < 1:
        raise ValueError("concurrency must be 1-100; rate and duration must be positive")

    output_path = output_path or ROOT / "data" / "workload_runs" / f"workload-{datetime.now(UTC):%Y%m%dT%H%M%SZ}.jsonl"
    output_path.parent.mkdir(parents=True, exist_ok=True)
    engine = create_engine(
        database or database_url(),
        pool_size=concurrency,
        max_overflow=0,
        pool_pre_ping=True,
    )
    wall_started = time.monotonic()
    try:
        tables = qualified_tables(engine)
        samples = load_sample_ids(engine, tables)
        choices = QUERY_TYPES if query_type == "all" else (query_type,)
        stop_at = time.monotonic() + duration_seconds
        record_lock = threading.Lock()
        records: list[dict[str, Any]] = []
        worker_interval = concurrency / rate

        def worker(worker_id: int) -> None:
            rng = random.Random(worker_id + time.time_ns())
            time.sleep(min(worker_id / rate, duration_seconds))
            while time.monotonic() < stop_at:
                started = time.monotonic()
                started_at = datetime.now(UTC).isoformat()
                selected = rng.choice(choices)
                error = None
                try:
                    execute_query(engine, tables, samples, selected, rng)
                except SQLAlchemyError as exc:
                    error = f"{type(exc).__name__}: {exc}"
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
                    records.append(record)
                    with output_path.open("a", encoding="utf-8") as output:
                        output.write(json.dumps(record, sort_keys=True) + "\n")
                time.sleep(max(0, worker_interval - (time.monotonic() - started)))

        with ThreadPoolExecutor(max_workers=concurrency) as executor:
            list(executor.map(worker, range(concurrency)))
    finally:
        engine.dispose()

    latencies = sorted(record["latency_ms"] for record in records)
    error_count = sum(not record["success"] for record in records)
    elapsed = time.monotonic() - wall_started
    return {
        "query_type": query_type,
        "concurrency": concurrency,
        "target_rate_qps": rate,
        "duration_seconds": round(elapsed, 3),
        "queries": len(records),
        "actual_rate_qps": round(len(records) / elapsed, 3) if elapsed else 0,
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
    parser.add_argument("--duration-seconds", type=int, default=60)
    parser.add_argument("--output", type=Path, help="JSONL query record path")
    return parser


def main() -> None:
    args = build_parser().parse_args()
    print(
        json.dumps(
            run_workload(
                query_type=args.query,
                concurrency=args.concurrency,
                rate=args.rate,
                duration_seconds=args.duration_seconds,
                output_path=args.output,
            ),
            indent=2,
        )
    )


if __name__ == "__main__":
    main()

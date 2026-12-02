"""Assemble bounded model context from validated incident and diagnostic data."""

from collections.abc import Mapping

from pydantic import AwareDatetime, Field

from .schemas import Contract, EvidenceReference, Incident, ShortText, TimeWindow


class TableSummary(Contract):
    name: ShortText
    purpose: ShortText
    keys: tuple[ShortText, ...]
    diagnostic_columns: tuple[ShortText, ...]


# Logical Olist relationships, independent of the constraints installed by the CSV loader.
OLIST_CATALOG_VERSION = "olist-v1"
OLIST_CATALOG = (
    TableSummary(
        name="olist_customers_dataset", purpose="Customer identities and locations",
        keys=("customer_id joins orders", "customer_unique_id groups repeat customers"),
        diagnostic_columns=("customer_id", "customer_unique_id", "customer_state"),
    ),
    TableSummary(
        name="olist_orders_dataset", purpose="Order headers and fulfillment status",
        keys=("order_id joins items, payments and reviews", "customer_id joins customers"),
        diagnostic_columns=("order_id", "customer_id", "order_status", "order_purchase_timestamp"),
    ),
    TableSummary(
        name="olist_order_items_dataset", purpose="Individual items sold within an order",
        keys=("order_id and order_item_id identify an item", "product_id joins products", "seller_id joins sellers"),
        diagnostic_columns=("order_id", "product_id", "seller_id", "price", "freight_value"),
    ),
    TableSummary(
        name="olist_order_payments_dataset", purpose="Payment entries and amounts per order",
        keys=("order_id and payment_sequential identify a payment entry",),
        diagnostic_columns=("order_id", "payment_type", "payment_value"),
    ),
    TableSummary(
        name="olist_products_dataset", purpose="Product categories and physical attributes",
        keys=("product_id joins order items",),
        diagnostic_columns=("product_id", "product_category_name"),
    ),
    TableSummary(
        name="olist_sellers_dataset", purpose="Seller identities and locations",
        keys=("seller_id joins order items",),
        diagnostic_columns=("seller_id", "seller_state"),
    ),
    TableSummary(
        name="olist_order_reviews_dataset", purpose="Customer reviews associated with orders",
        keys=("order_id joins orders",),
        diagnostic_columns=("order_id", "review_id", "review_score"),
    ),
)


class DatabaseTarget(Contract):
    schema_name: ShortText


class ColumnSummary(Contract):
    name: ShortText
    postgres_type: ShortText


class IndexSummary(Contract):
    name: ShortText
    columns: tuple[ShortText, ...] = Field(max_length=16)
    valid: bool


class ForeignKeySummary(Contract):
    columns: tuple[ShortText, ...] = Field(min_length=1, max_length=16)
    referenced_relation: ShortText
    referenced_columns: tuple[ShortText, ...] = Field(min_length=1, max_length=16)


class RelationOverview(Contract):
    name: ShortText
    columns: tuple[ColumnSummary, ...] = Field(default=(), max_length=24)
    primary_key: tuple[ShortText, ...] = Field(default=(), max_length=16)
    foreign_keys: tuple[ForeignKeySummary, ...] = Field(default=(), max_length=16)
    indexes: tuple[IndexSummary, ...] = Field(default=(), max_length=16)


class DatabaseOverview(Contract):
    database: ShortText
    schema_name: ShortText
    captured_at: AwareDatetime
    provenance: EvidenceReference
    postgres_version: ShortText | None = None
    max_connections: int | None = Field(default=None, ge=1)
    relations: tuple[RelationOverview, ...] = Field(default=(), max_length=7)


class WorkloadContext(Contract):
    run_id: ShortText
    database: ShortText
    window: TimeWindow
    query_type: ShortText
    target_rate_qps: float | None = Field(default=None, gt=0)
    concurrency: int | None = Field(default=None, ge=1)
    provenance: EvidenceReference


class Baseline(Contract):
    database: ShortText
    workload_type: ShortText
    window: TimeWindow
    p95_latency_ms: float = Field(ge=0)
    sample_count: int = Field(ge=1)
    provenance: EvidenceReference


class InvestigationContext(Contract):
    incident: Incident
    schema_name: ShortText
    catalog_version: ShortText
    tables: tuple[TableSummary, ...]
    database_overview: DatabaseOverview | None = None
    workload: WorkloadContext | None = None
    baseline: Baseline | None = None


def build_context(
    incident: Incident,
    *,
    targets: Mapping[str, DatabaseTarget],
    relevant_tables: tuple[str, ...] = (),
    overview: DatabaseOverview | None = None,
    workload: WorkloadContext | None = None,
    baseline: Baseline | None = None,
) -> InvestigationContext:
    """Build model input using only the configured target and matching evidence."""
    target = targets.get(incident.database)
    if target is None:
        raise ValueError("incident database is not a configured diagnostic target")

    selected = set(relevant_tables)
    tables = tuple(table for table in OLIST_CATALOG if not selected or table.name in selected)
    if selected - {table.name for table in tables}:
        raise ValueError("relevant tables must be in the Olist catalog")

    if overview is not None:
        if overview.database != incident.database or overview.schema_name != target.schema_name:
            raise ValueError("database overview does not match the configured target")
        table_names = {table.name for table in tables}
        overview = overview.model_copy(update={
            "relations": tuple(relation for relation in overview.relations if relation.name in table_names),
        })

    if workload is not None and (
        workload.run_id != incident.workload_run_id
        or workload.database != incident.database
        or (incident.window.end is not None and workload.window.start > incident.window.end)
        or (workload.window.end is not None and workload.window.end < incident.window.start)
    ):
        workload = None

    if baseline is not None and (
        workload is None
        or baseline.database != incident.database
        or baseline.workload_type != workload.query_type
        or baseline.window.end is None
        or baseline.window.end > incident.window.start
    ):
        baseline = None

    return InvestigationContext(
        incident=incident,
        schema_name=target.schema_name,
        catalog_version=OLIST_CATALOG_VERSION,
        tables=tables,
        database_overview=overview,
        workload=workload,
        baseline=baseline,
    )

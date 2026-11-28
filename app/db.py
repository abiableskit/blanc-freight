"""Database engine and the pipeline's bookkeeping tables. SQLite by default, PostgreSQL via DATABASE_URL."""
import os

from sqlalchemy import (Column, Float, ForeignKey, Integer, MetaData, String, Table, Text,
                        create_engine)


def _url() -> str:
    url = os.getenv("DATABASE_URL") or "sqlite:///./freight.db"
    if url.startswith("postgres://"):
        url = "postgresql+psycopg://" + url[len("postgres://"):]
    elif url.startswith("postgresql://"):
        url = "postgresql+psycopg://" + url[len("postgresql://"):]
    return url


def make_engine(url: str | None = None):
    url = url or _url()
    kwargs = {"pool_pre_ping": True}
    if url.startswith("sqlite"):
        kwargs["connect_args"] = {"check_same_thread": False}
    return create_engine(url, **kwargs)


meta = MetaData()

runs = Table(
    "pipeline_runs", meta,
    Column("id", Integer, primary_key=True, autoincrement=True),
    Column("trigger", String(32), nullable=False),
    Column("status", String(16), nullable=False),        # running, published, rejected, nothing_new, error
    Column("started_at", String(32), nullable=False),
    Column("finished_at", String(32)),
    Column("batch_dates", Text),
    Column("files_in", Integer, default=0),
    Column("rows_bronze_new", Integer, default=0),
    Column("rows_silver", Integer, default=0),
    Column("rows_gold", Integer, default=0),
    Column("rows_quarantined", Integer, default=0),
    Column("rows_quarantined_new", Integer, default=0),
    Column("stage_ms", Text),                            # JSON {stage: milliseconds}
    Column("message", Text),
)

files = Table(
    "landing_files", meta,
    Column("id", Integer, primary_key=True, autoincrement=True),
    Column("run_id", Integer, ForeignKey("pipeline_runs.id"), nullable=False),
    Column("file_name", String(128), nullable=False),
    Column("source", String(16), nullable=False),
    Column("batch_date", String(10), nullable=False),
    Column("checksum", String(64), nullable=False),
    Column("rows", Integer, nullable=False),
    Column("columns", Text, nullable=False),
    Column("status", String(16), nullable=False),        # pending, accepted, rejected
    Column("ingested_at", String(32), nullable=False),
)

bronze = Table(
    "bronze_records", meta,
    Column("id", Integer, primary_key=True, autoincrement=True),
    Column("file_id", Integer, ForeignKey("landing_files.id"), nullable=False, index=True),
    Column("source", String(16), nullable=False, index=True),
    Column("source_row", Integer, nullable=False),       # 1-based data row in the source file
    Column("record_key", String(64), index=True),        # shipment_ref / txn_id where present
    Column("payload", Text, nullable=False),             # the row exactly as read, as JSON text
)

quarantine = Table(
    "quarantine", meta,
    Column("id", Integer, primary_key=True, autoincrement=True),
    Column("run_id", Integer, ForeignKey("pipeline_runs.id"), nullable=False, index=True),
    Column("bronze_id", Integer, ForeignKey("bronze_records.id"), nullable=False),
    Column("source", String(16), nullable=False),
    Column("record_key", String(64)),
    Column("rule", String(48), nullable=False),
    Column("detail", Text),
)

checks = Table(
    "check_results", meta,
    Column("id", Integer, primary_key=True, autoincrement=True),
    Column("run_id", Integer, ForeignKey("pipeline_runs.id"), nullable=False, index=True),
    Column("name", String(64), nullable=False),
    Column("layer", String(16), nullable=False),
    Column("severity", String(8), nullable=False),       # error blocks publishing, warn does not
    Column("status", String(8), nullable=False),         # pass, warn, fail
    Column("observed", String(64)),
    Column("expected", String(64)),
    Column("detail", Text),
)

kv = Table(
    "pipeline_state", meta,
    Column("key", String(32), primary_key=True),
    Column("value", String(64)),
)

dim_route = Table(
    "dim_route", meta,
    Column("route_code", String(16), primary_key=True),
    Column("origin", String(32)), Column("destination", String(32)),
    Column("default_km", Float), Column("toll_bwp", Float), Column("cross_border", Integer),
)
dim_customer = Table(
    "dim_customer", meta,
    Column("customer_code", String(8), primary_key=True), Column("customer_name", String(64)),
)
dim_vehicle = Table(
    "dim_vehicle", meta,
    Column("vehicle_id", String(8), primary_key=True), Column("vehicle_type", String(32)),
    Column("litres_per_km", Float), Column("fixed_cost_per_km", Float), Column("tank_litres", Float),
)

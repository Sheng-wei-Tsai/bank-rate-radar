"""Schema and storage.

``rates`` holds the current value of every rate the radar has seen.
``rate_changes`` gets a row only when a rate actually moves, so daily ingests
of ~unchanged data stay cheap and the change feed is the interesting part.
A rate that disappears from a bank's products is marked inactive, not deleted.
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass
from datetime import datetime

from sqlalchemy import (
    JSON,
    Boolean,
    Column,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    MetaData,
    Numeric,
    String,
    Table,
    Text,
    and_,
    create_engine,
    insert,
    select,
    update,
)
from sqlalchemy.engine import Connection, Engine

from .normalise import RateRecord

metadata = MetaData()

RATE = Numeric(10, 6)
TIER = Numeric(18, 4)

brands = Table(
    "brands",
    metadata,
    Column("id", String(64), primary_key=True),
    Column("name", Text, nullable=False),
    Column("public_base_uri", Text, nullable=False),
    Column("last_ingested_at", DateTime(timezone=True)),
    Column("last_error", Text),
)

rates = Table(
    "rates",
    metadata,
    Column("key", String(32), primary_key=True),
    Column("brand_id", String(64), ForeignKey("brands.id"), nullable=False),
    Column("product_id", String(128), nullable=False),
    Column("product_name", Text, nullable=False),
    Column("category", String(64), nullable=False),
    Column("kind", String(16), nullable=False),
    Column("rate_type", String(32), nullable=False),
    Column("loan_purpose", String(32)),
    Column("repayment_type", String(32)),
    Column("term", String(16)),
    Column("tier_name", Text),
    Column("tier_unit", String(16)),
    Column("tier_min", TIER),
    Column("tier_max", TIER),
    Column("tier_kind", String(16)),
    Column("conditions", JSON, nullable=False, default=list),
    Column("rate", RATE, nullable=False),
    Column("comparison_rate", RATE),
    Column("first_seen_at", DateTime(timezone=True), nullable=False),
    Column("last_seen_at", DateTime(timezone=True), nullable=False),
    Column("last_changed_at", DateTime(timezone=True), nullable=False),
    Column("active", Boolean, nullable=False, default=True),
    Index("ix_rates_search", "category", "active", "rate_type"),
    Index("ix_rates_brand_category", "brand_id", "category"),
)

rate_changes = Table(
    "rate_changes",
    metadata,
    Column("id", Integer, primary_key=True, autoincrement=True),
    Column("rate_key", String(32), ForeignKey("rates.key"), nullable=False),
    Column("observed_at", DateTime(timezone=True), nullable=False),
    Column("old_rate", RATE, nullable=False),
    Column("new_rate", RATE, nullable=False),
    Column("old_comparison_rate", RATE),
    Column("new_comparison_rate", RATE),
    Index("ix_rate_changes_observed", "observed_at"),
    Index("ix_rate_changes_key", "rate_key"),
)


def make_engine(url: str) -> Engine:
    return create_engine(url, pool_pre_ping=True)


def create_schema(engine: Engine) -> None:
    metadata.create_all(engine)


def upsert_brand(conn: Connection, brand_id: str, name: str, base_uri: str) -> None:
    exists = conn.execute(select(brands.c.id).where(brands.c.id == brand_id)).first()
    values = {"name": name, "public_base_uri": base_uri}
    if exists:
        conn.execute(update(brands).where(brands.c.id == brand_id).values(**values))
    else:
        conn.execute(insert(brands).values(id=brand_id, **values))


def mark_brand(conn: Connection, brand_id: str, at: datetime, error: str | None) -> None:
    values: dict = {"last_error": error}
    if error is None:
        values["last_ingested_at"] = at
    conn.execute(update(brands).where(brands.c.id == brand_id).values(**values))


@dataclass
class StoreResult:
    new: int = 0
    changed: int = 0
    unchanged: int = 0
    withdrawn: int = 0


_RECORD_FIELDS = (
    "brand_id",
    "product_id",
    "product_name",
    "category",
    "kind",
    "rate_type",
    "loan_purpose",
    "repayment_type",
    "term",
    "tier_name",
    "tier_unit",
    "tier_min",
    "tier_max",
    "tier_kind",
)


def store_rates(
    conn: Connection,
    brand_id: str,
    category: str,
    records: Iterable[RateRecord],
    observed_at: datetime,
    complete: bool = True,
) -> StoreResult:
    """Apply one ingest of a brand's category.

    ``complete`` means every product in the category was read. Only then are
    rates that were not seen marked inactive: a partial read (some product
    pages failed) must not withdraw rates that are probably still offered.
    """
    result = StoreResult()
    existing = {
        row.key: row
        for row in conn.execute(
            select(rates.c.key, rates.c.rate, rates.c.comparison_rate, rates.c.active).where(
                and_(rates.c.brand_id == brand_id, rates.c.category == category)
            )
        )
    }
    seen: set[str] = set()
    for rec in records:
        if rec.key in seen:
            continue
        seen.add(rec.key)
        descriptive = {f: getattr(rec, f) for f in _RECORD_FIELDS}
        descriptive["conditions"] = list(rec.conditions)
        old = existing.get(rec.key)
        if old is None:
            conn.execute(
                insert(rates).values(
                    key=rec.key,
                    rate=rec.rate,
                    comparison_rate=rec.comparison_rate,
                    first_seen_at=observed_at,
                    last_seen_at=observed_at,
                    last_changed_at=observed_at,
                    active=True,
                    **descriptive,
                )
            )
            result.new += 1
            continue

        moved = old.rate != rec.rate or old.comparison_rate != rec.comparison_rate
        values = dict(descriptive, last_seen_at=observed_at, active=True)
        if moved:
            conn.execute(
                insert(rate_changes).values(
                    rate_key=rec.key,
                    observed_at=observed_at,
                    old_rate=old.rate,
                    new_rate=rec.rate,
                    old_comparison_rate=old.comparison_rate,
                    new_comparison_rate=rec.comparison_rate,
                )
            )
            values.update(rate=rec.rate, comparison_rate=rec.comparison_rate, last_changed_at=observed_at)
            result.changed += 1
        else:
            result.unchanged += 1
        conn.execute(update(rates).where(rates.c.key == rec.key).values(**values))

    if complete:
        gone = [k for k, row in existing.items() if k not in seen and row.active]
        if gone:
            conn.execute(update(rates).where(rates.c.key.in_(gone)).values(active=False))
        result.withdrawn = len(gone)
    return result

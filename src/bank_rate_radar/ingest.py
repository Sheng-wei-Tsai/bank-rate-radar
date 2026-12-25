"""Daily ingest: CDR Register -> each bank's products -> rates table.

    uv run radar-ingest --brands CommBank,Westpac
    uv run radar-ingest --all

A failure at one bank is recorded on that brand and never stops the others.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import sys
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime

import httpx
from sqlalchemy.engine import Engine

from . import db
from .cdr import CdrClient, CdrError
from .config import DEFAULT_CATEGORIES, Settings, get_settings
from .normalise import RateRecord, normalise_product

log = logging.getLogger("radar.ingest")


@dataclass
class BrandReport:
    brand: str
    products: int = 0
    rates: int = 0
    new: int = 0
    changed: int = 0
    unchanged: int = 0
    withdrawn: int = 0
    product_errors: int = 0
    skipped_values: int = 0
    error: str | None = None
    versions: dict[str, int] = field(default_factory=dict)


def brand_key(brand: dict) -> str:
    """The Register's brand ID. A few older entries carry only an interimId."""
    return brand.get("dataHolderBrandId") or brand["interimId"]


async def _read_category(
    client: CdrClient, base: str, category: str, sem: asyncio.Semaphore, brand_id: str, report: BrandReport
) -> tuple[list[RateRecord], bool]:
    listed = await client.products(base, category)
    # Some banks ignore the category filter and list other categories' products too
    # (AMP listed home loans under TERM_DEPOSITS). Those are read under their own category.
    summaries = [p for p in listed if p.get("productCategory") in (None, category)]
    if len(summaries) < len(listed):
        log.info(
            "%s: ignored %d products listed under %s from another category",
            report.brand,
            len(listed) - len(summaries),
            category,
        )
    complete = True

    async def one(pid: str) -> list[RateRecord]:
        nonlocal complete
        async with sem:
            try:
                detail = await client.product(base, pid)
            except CdrError as exc:
                log.warning("product %s: %s", pid, exc)
                report.product_errors += 1
                complete = False
                return []
        recs, problems = normalise_product(brand_id, detail)
        report.skipped_values += len(problems)
        return recs

    results = await asyncio.gather(*(one(p["productId"]) for p in summaries if p.get("productId")))
    report.products += len(summaries)
    return [r for batch in results for r in batch], complete


async def ingest_brand(
    client: CdrClient, engine: Engine, brand: dict, categories: tuple[str, ...], concurrency: int
) -> BrandReport:
    brand_id = brand_key(brand)
    base = brand["publicBaseUri"]
    report = BrandReport(brand=brand["brandName"])
    now = datetime.now(UTC)
    with engine.begin() as conn:
        db.upsert_brand(conn, brand_id, brand["brandName"], base)
    sem = asyncio.Semaphore(concurrency)
    try:
        for category in categories:
            records, complete = await _read_category(client, base, category, sem, brand_id, report)
            with engine.begin() as conn:
                res = db.store_rates(conn, brand_id, category, records, now, complete=complete)
            report.rates += len(records)
            report.new += res.new
            report.changed += res.changed
            report.unchanged += res.unchanged
            report.withdrawn += res.withdrawn
    except CdrError as exc:
        report.error = str(exc)
    except Exception as exc:
        # Anything unexpected at one bank (odd data, a network error) is that bank's
        # failure only; it must never stop the others.
        log.exception("brand %s failed", report.brand)
        report.error = f"{type(exc).__name__}: {exc}"
    host = httpx.URL(base).host
    report.versions = {ep: v for (h, ep), v in client.negotiated.items() if h == host}
    with engine.begin() as conn:
        db.mark_brand(conn, brand_id, now, report.error)
    return report


async def run(
    engine: Engine,
    settings: Settings,
    brand_names: list[str] | None,
    categories: tuple[str, ...] = DEFAULT_CATEGORIES,
    http: httpx.AsyncClient | None = None,
) -> list[BrandReport]:
    owns_http = http is None
    http = http or httpx.AsyncClient(
        timeout=settings.request_timeout,
        headers={"user-agent": settings.user_agent, "accept": "application/json"},
        follow_redirects=True,
    )
    try:
        client = CdrClient(http, backoff_seconds=settings.retry_backoff_seconds)
        registry = await client.brands(settings.register_url)
        wanted = {n.casefold() for n in brand_names} if brand_names else None
        selected = [
            b
            for b in registry
            if b.get("publicBaseUri")
            and (b.get("dataHolderBrandId") or b.get("interimId"))
            and (wanted is None or b["brandName"].casefold() in wanted)
        ]
        if wanted:
            missing = wanted - {b["brandName"].casefold() for b in selected}
            for name in sorted(missing):
                log.warning("brand not in the CDR Register: %s", name)
        db.create_schema(engine)
        # Banks are independent, so read them concurrently, but only a few at a time.
        # Each bank still gets its own request limit, and gather keeps Register order.
        limit = asyncio.Semaphore(settings.brand_concurrency)

        async def one(brand: dict) -> BrandReport:
            async with limit:
                return await ingest_brand(client, engine, brand, categories, settings.concurrency_per_brand)

        return list(await asyncio.gather(*(one(b) for b in selected)))
    finally:
        if owns_http:
            await http.aclose()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Ingest Australian bank rates from the Consumer Data Right APIs.")
    who = parser.add_mutually_exclusive_group(required=True)
    who.add_argument(
        "--brands", help="Comma-separated brand names as listed in the CDR Register, e.g. CommBank,Westpac"
    )
    who.add_argument("--all", action="store_true", help="Every banking brand in the CDR Register")
    parser.add_argument("--categories", default=",".join(DEFAULT_CATEGORIES))
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s %(message)s")

    settings = get_settings()
    engine = db.make_engine(settings.database_url)
    names = None if args.all else [n.strip() for n in args.brands.split(",") if n.strip()]
    cats = tuple(c.strip() for c in args.categories.split(",") if c.strip())
    reports = asyncio.run(run(engine, settings, names, cats))
    print(json.dumps([asdict(r) for r in reports], indent=2))
    failed = [r for r in reports if r.error]
    return 1 if reports and len(failed) == len(reports) else 0


if __name__ == "__main__":
    sys.exit(main())

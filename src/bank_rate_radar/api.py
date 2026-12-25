"""Read API over the ingested rates.

uv run uvicorn bank_rate_radar.api:app --reload
"""

from __future__ import annotations

import re
from collections import Counter
from datetime import UTC, datetime, timedelta, timezone
from decimal import Decimal
from functools import lru_cache
from pathlib import Path
from typing import Annotated, Literal

from fastapi import Depends, FastAPI, HTTPException, Query
from fastapi.responses import Response
from pydantic import AfterValidator, BaseModel
from sqlalchemy import and_, select, text
from sqlalchemy.engine import Engine

from . import card_terms, db
from .config import get_settings

app = FastAPI(
    title="Bank Rate Radar",
    description="Australian bank home-loan and savings rates from the Consumer Data Right APIs, with change history.",
    version="0.1.0",
)


WEB = Path(__file__).parent / "web"
PAGES = {
    "/": ("index.html", "text/html; charset=utf-8"),
    "/app.js": ("app.js", "text/javascript; charset=utf-8"),
    "/cards.js": ("cards.js", "text/javascript; charset=utf-8"),
    "/app.css": ("app.css", "text/css; charset=utf-8"),
    "/logo.svg": ("logo.svg", "image/svg+xml"),
    **{f"/card-{key}.png": (f"card-{key}.png", "image/png") for key in ("hsbc", "zero", "basic", "rewards")},
    "/banks.png": ("banks.png", "image/png"),
}
# The page loads only its own files and calls only this API. Bank data is shown as
# text, and this policy blocks any injected script even if that ever slipped.
SECURITY_HEADERS = {
    "Content-Security-Policy": (
        "default-src 'none'; script-src 'self'; style-src 'self'; connect-src 'self'; "
        "img-src 'self'; base-uri 'none'; form-action 'none'; frame-ancestors 'none'"
    ),
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "no-referrer",
    "Cache-Control": "public, max-age=300",
}


def _page(path: str):
    name, media_type = PAGES[path]
    body = (WEB / name).read_bytes()

    def serve() -> Response:
        return Response(body, media_type=media_type, headers=SECURITY_HEADERS)

    return serve


for _path in PAGES:
    app.add_api_route(_path, _page(_path), methods=["GET"], include_in_schema=False)


@lru_cache
def _engine() -> Engine:
    return db.make_engine(get_settings().database_url)


def get_engine() -> Engine:
    return _engine()


EngineDep = Annotated[Engine, Depends(get_engine)]


def _pct(v: Decimal | None) -> float | None:
    return None if v is None else float(round(Decimal(v) * 100, 2))


def _as_utc(value: datetime) -> datetime:
    """SQLite drops the time zone; every stored time is UTC, so say so in the JSON."""
    return value if value.tzinfo else value.replace(tzinfo=UTC)


UtcDatetime = Annotated[datetime, AfterValidator(_as_utc)]


class Brand(BaseModel):
    id: str
    name: str
    last_ingested_at: UtcDatetime | None
    last_error: str | None


class Rate(BaseModel):
    key: str
    brand: str
    product: str
    category: str
    rate_type: str
    rate_percent: float
    comparison_rate_percent: float | None
    loan_purpose: str | None
    repayment_type: str | None
    term: str | None
    tier: str | None
    conditions: list[str]
    restricted: bool
    purpose_note: str | None
    unusual: bool
    more_rates: int
    last_changed_at: UtcDatetime
    last_seen_at: UtcDatetime
    last_seen_status: Literal["current", "stale", "unknown"]
    lvr_rule: str | None


class Change(BaseModel):
    key: str
    brand: str
    product: str
    rate_type: str
    loan_purpose: str | None
    repayment_type: str | None
    term: str | None
    observed_at: UtcDatetime
    old_rate_percent: float
    new_rate_percent: float
    change_bps: int
    old_comparison_rate_percent: float | None = None
    new_comparison_rate_percent: float | None = None


def _percent_bounds(row):
    lo, hi = row.tier_min, row.tier_max
    # Both ends use the same scale, even for a band like 1–75.
    if any(v is not None and v > 1.5 for v in (lo, hi)):
        return (lo / 100 if lo is not None else None, hi / 100 if hi is not None else None)
    return lo, hi


def _tier_label(row) -> str | None:
    if not row.tier_name:
        return None
    if row.tier_unit == "PERCENT" or row.tier_kind == "LVR":
        lo, hi = _percent_bounds(row)
        fmt = lambda v: f"{float(v) * 100:g}%"  # noqa: E731
    else:
        lo, hi = row.tier_min, row.tier_max
        fmt = lambda v: f"{float(v):,.0f}"  # noqa: E731
    span = " to ".join(fmt(v) for v in (lo, hi) if v is not None)
    return f"{row.tier_name} {span}".strip()


def get_card_states():
    # Local preview only. Lambda overrides this dependency with the private snapshot.
    return card_terms.initial()


@app.get("/card-terms")
def get_card_terms(response: Response, states: Annotated[dict, Depends(get_card_states)]):
    response.headers["Cache-Control"] = "no-store"
    return states


@app.get("/health")
def health(engine: EngineDep) -> dict:
    with engine.connect() as conn:
        conn.execute(text("select 1"))
    return {"status": "ok"}


@app.get("/brands", response_model=list[Brand])
def list_brands(engine: EngineDep) -> list[dict]:
    with engine.connect() as conn:
        rows = conn.execute(select(db.brands).order_by(db.brands.c.name))
        return [dict(r._mapping) for r in rows]


# Banks put the percentage before or after LVR, sometimes without a space.
LVR_PERCENT = r"\d{1,3}(?:\.\d+)?"
LVR_BAND = rf"([<>]?)\s*({LVR_PERCENT})\s*%?(?:\s*-\s*({LVR_PERCENT})\s*%?)?"
LVR_FIRST = re.compile(rf"\bLVR\s*{LVR_BAND}(?![\w.]|\s*(?:yr|year)s?\b)", re.I)
LVR_LAST = re.compile(rf"(?<![\w.]){LVR_BAND}\s*LVR\b", re.I)


def name_lvr_band(product: str) -> tuple[Decimal | None, Decimal | None] | None:
    match = LVR_FIRST.search(product) or LVR_LAST.search(product)
    if not match:
        return None
    operator, first, second = match.groups()
    value = Decimal(first) / 100
    if second:
        upper = Decimal(second) / 100
        return (value, upper) if value < upper <= 1 else None
    if value > 1:
        return None
    return (value, None) if operator == ">" else (None, value)


def _tier_band(row):
    if row.tier_kind == "LVR" or (row.category == "RESIDENTIAL_MORTGAGES" and row.tier_unit == "PERCENT"):
        if row.tier_min is not None or row.tier_max is not None:
            return _percent_bounds(row)
    return None


def _lvr_band(row):
    return _tier_band(row) or name_lvr_band(row.product_name)


BRISBANE = timezone(timedelta(hours=10))
REFRESH_HOUR = 6


def expected_refresh(now: datetime | None = None) -> datetime:
    """Most recent 06:00 Brisbane daily ingest that should already have finished."""
    local = _as_utc(now or datetime.now(UTC)).astimezone(BRISBANE)
    today = local.replace(hour=REFRESH_HOUR, minute=0, second=0, microsecond=0)
    return today if local >= today else today - timedelta(days=1)


def last_seen_status(last_seen_at: datetime | None, now: datetime | None = None) -> str:
    if last_seen_at is None:
        return "unknown"
    seen = _as_utc(last_seen_at).astimezone(BRISBANE)
    return "stale" if seen < expected_refresh(now) else "current"


def _lvr_rule(row):
    if row.category != "RESIDENTIAL_MORTGAGES":
        return None
    tier = _tier_band(row)
    band = tier or name_lvr_band(row.product_name)
    if not band:
        return None
    low, high = band
    limits = []
    if low:
        limits.append(f"above {float(low * 100):g}%")
    if high is not None:
        limits.append(f"up to {float(high * 100):g}%")
    source = "bank tier" if tier else "inferred from name"
    return f"LVR {' and '.join(limits)} · {source}" if limits else None


SPECIAL_PURPOSES = [
    (
        re.compile(
            r"\b(?:fhb|first home (?:loan|buyers?)|(?:government|deposit|home guarantee|home buyers) scheme)\b", re.I
        ),
        "First home buyers / government scheme",
    ),
    (re.compile(r"\b(?:eco|green|clean energy|sustainable upgrades)\b", re.I), "Energy-efficient homes"),
    (re.compile(r"\b(?:construction|land loan)\b", re.I), "Building or land"),
    (re.compile(r"\b(?:bridging|relocation loan)\b", re.I), "Bridging"),
    (re.compile(r"\breverse mortgage\b", re.I), "Reverse mortgage"),
]


def purpose_note(product: str, tier: str | None) -> str | None:
    for pattern, label in SPECIAL_PURPOSES:
        if pattern.search(product) or pattern.search(tier or ""):
            return label
    return None


UNUSUAL_DEPOSIT_RATE = Decimal("0.08")

# Scheme names in a product title are strong signals. In conditions they can
# just be one item in a list of supported loan types, so require eligibility wording.
# The STAFF eligibility type alone proves nothing: SWSbank lists it on ordinary term deposits.
RESTRICTED_GROUP = r"(?:staff(?![- ]assisted)|veterans?|defence force|dhoas|essential[- ]workers?)"
RESTRICTED_NAME = re.compile(rf"\b(?:{RESTRICTED_GROUP}|team member)\b", re.I)
# Ordinary term deposits often list Business among several eligible groups.
RESTRICTED_DEPOSIT_NAME = re.compile(
    r"\b(?:business|bus|firstbiz|commercial|smsf|trust|self[- ]?managed super ?fund|superannuation|diy super"
    r"|farm management|fmd|(?:pre)?school|solicitors only)\b",
    re.I,
)
CLUB_NAME = re.compile(r"\b(?:clubs?|community|society)\b", re.I)
ORGANISATION = re.compile(r"^business\b|\b(?:clubs?|community|not[- ]for[- ]profit)\b", re.I)
PERSONAL = re.compile(r"^(?:natural person|max age)\b", re.I)
RESTRICTED_CONDITION = re.compile(
    rf"\b{RESTRICTED_GROUP}[- ]only\b|\bADF (?:members|milestones?)\b"
    r"|\bonly available to [^.]{0,40}\bemployees\b"
    r"|\b(?:restricted to|only (?:for|to|available to)|must be|eligible as per)\s+"
    r"(?:(?:an?|the|eligible|current|former|australian|member of|department of)\s+)*"
    rf"{RESTRICTED_GROUP}\b",
    re.I,
)
WINNERS = re.compile(r"\b(?:winners? of (?:the )?[^.]{0,80}competition|competition winners?)\b", re.I)
# "Must have a loan" alone can describe refinancing from another bank, so look for
# wording that ties it to this one.
LINKED_LOAN = re.compile(
    r"\bmust (?:already )?have (?:or be approved for [^.]{0,40}\bloan|[^.]{0,30}\bloan with us)\b",
    re.I,
)


def is_restricted(product: str, conditions: list[str], *, kind: str = "lending") -> bool:
    if kind == "deposit":
        if RESTRICTED_DEPOSIT_NAME.search(product):
            return True
        if (
            CLUB_NAME.search(product)
            and "christmas club" not in product.lower()
            and not any(PERSONAL.search(c) for c in conditions)
            and any(ORGANISATION.search(c) for c in conditions)
        ):
            return True
    if RESTRICTED_NAME.search(product) or WINNERS.search(product):
        return True
    return any(RESTRICTED_CONDITION.search(c) or WINNERS.search(c) or LINKED_LOAN.search(c) for c in conditions)


def equivalent_terms(term: str) -> tuple[str, ...]:
    if term in ("P1Y", "P12M", "P365D"):
        return ("P1Y", "P12M", "P365D")
    # Stored terms have room for 14 digits between P and the unit.
    match = re.fullmatch(r"P([1-9][0-9]{0,13})([YM])", term)
    if match:
        amount = int(match[1])
        if match[2] == "Y":
            return term, f"P{amount * 12}M"
        if amount % 12 == 0:
            return term, f"P{amount // 12}Y"
    return (term,)


@app.get("/rates", response_model=list[Rate])
def list_rates(
    engine: EngineDep,
    category: str = "RESIDENTIAL_MORTGAGES",
    rate_type: str | None = Query(None, description="VARIABLE, FIXED, BONUS, ..."),
    loan_purpose: str | None = Query(None, description="OWNER_OCCUPIED or INVESTMENT"),
    repayment_type: str | None = Query(None, description="PRINCIPAL_AND_INTEREST or INTEREST_ONLY"),
    term: str | None = Query(None, description="Fixed or introductory period, e.g. P2Y"),
    lvr: float | None = Query(None, gt=0, le=1, description="Loan-to-value ratio, e.g. 0.8 for 80%"),
    kind: Literal["lending", "deposit"] | None = Query(
        None, description="Default: deposit rates for savings and term deposits, lending rates otherwise"
    ),
    order: Literal["asc", "desc"] | None = Query(
        None, description="Default: lowest first for loans, highest for deposits"
    ),
    include_restricted: bool = True,
    include_special: bool = True,
    one_per_product: bool = False,
    limit: int = Query(20, ge=1, le=200),
) -> list[Rate]:
    r, b = db.rates, db.brands
    conds = [r.c.active.is_(True), r.c.category == category]
    for col, val in (
        (r.c.rate_type, rate_type),
        (r.c.loan_purpose, loan_purpose),
        (r.c.repayment_type, repayment_type),
    ):
        if val:
            conds.append(col == val)
    if term:
        conds.append(r.c.term.in_(equivalent_terms(term)))
    lvr_d = Decimal(str(lvr)) if lvr is not None else None
    deposit_category = category in ("TRANS_AND_SAVINGS_ACCOUNTS", "TERM_DEPOSITS")
    # Transaction accounts also carry overdraft (lending) rates; never rank those as savings.
    wanted_kind = kind or ("deposit" if deposit_category else "lending")
    conds.append(r.c.kind == wanted_kind)
    if wanted_kind == "lending":
        # A 0% "lending rate" is a subsidy or fee-assistance product, not a loan anyone can compare.
        conds.append(r.c.rate > 0)
    ascending = order == "asc" if order else not deposit_category
    q = (
        select(r, b.c.name.label("brand"))
        .join(b, b.c.id == r.c.brand_id)
        .where(and_(*conds))
        .order_by(r.c.rate.asc() if ascending else r.c.rate.desc(), b.c.name, r.c.product_name, r.c.key)
    )
    home_loans = wanted_kind == "lending" and category == "RESIDENTIAL_MORTGAGES"
    # Count all matching siblings, even beyond the page. Keep only the rows to display.
    counts = Counter()
    matched = []
    with engine.connect() as conn:
        for row in conn.execute(q):
            known_lvr = False
            if lvr_d is not None:
                band = _lvr_band(row)
                if band:
                    low, high = band
                    # At a shared edge (e.g. 80%), only the lower band matches.
                    if (low is not None and low != 0 and lvr_d <= low) or (high is not None and lvr_d > high):
                        continue
                    known_lvr = True
            note = purpose_note(row.product_name, row.tier_name) if home_loans else None
            if note and not include_special:
                continue
            restricted = is_restricted(row.product_name, row.conditions or [], kind=row.kind)
            if restricted and not include_restricted:
                continue
            product = (row.brand, row.product_name)
            counts[product] += 1
            matched.append((row, restricted, note, known_lvr))
    # Known matching bands stay ahead of unknown limits, then grouping and the page limit.
    # Rate order from the query is preserved inside each group.
    if lvr_d is not None:
        matched.sort(key=lambda item: 0 if item[3] else 1)
    selected = []
    grouped = Counter()
    for row, restricted, note, _known in matched:
        product = (row.brand, row.product_name)
        grouped[product] += 1
        if len(selected) < limit and (not one_per_product or grouped[product] == 1):
            selected.append((row, restricted, note))
    now = datetime.now(UTC)
    return [
        Rate(
            restricted=restricted,
            purpose_note=note,
            unusual=row.kind == "deposit" and row.rate > UNUSUAL_DEPOSIT_RATE,
            more_rates=counts[row.brand, row.product_name] - 1,
            key=row.key,
            brand=row.brand,
            product=row.product_name,
            category=row.category,
            rate_type=row.rate_type,
            rate_percent=_pct(row.rate),
            comparison_rate_percent=_pct(row.comparison_rate),
            loan_purpose=row.loan_purpose,
            repayment_type=row.repayment_type,
            term=row.term,
            tier=_tier_label(row),
            conditions=row.conditions or [],
            last_changed_at=row.last_changed_at,
            last_seen_at=row.last_seen_at,
            last_seen_status=last_seen_status(row.last_seen_at, now),
            lvr_rule=_lvr_rule(row),
        )
        for row, restricted, note in selected
    ]


@app.get("/changes", response_model=list[Change])
def list_changes(
    engine: EngineDep,
    days: int = Query(30, ge=1, le=365),
    category: str | None = None,
    limit: int = Query(100, ge=1, le=500),
) -> list[Change]:
    r, b, c = db.rates, db.brands, db.rate_changes
    since = datetime.now(UTC) - timedelta(days=days)
    conds = [c.c.observed_at >= since]
    if category:
        conds.append(r.c.category == category)
    q = (
        select(
            c, r.c.product_name, r.c.rate_type, r.c.loan_purpose, r.c.repayment_type, r.c.term, b.c.name.label("brand")
        )
        .join(r, r.c.key == c.c.rate_key)
        .join(b, b.c.id == r.c.brand_id)
        .where(and_(*conds))
        .order_by(c.c.observed_at.desc(), b.c.name)
        .limit(limit)
    )
    with engine.connect() as conn:
        return [
            Change(
                key=row.rate_key,
                brand=row.brand,
                product=row.product_name,
                rate_type=row.rate_type,
                loan_purpose=row.loan_purpose,
                repayment_type=row.repayment_type,
                term=row.term,
                observed_at=row.observed_at,
                old_rate_percent=_pct(row.old_rate),
                new_rate_percent=_pct(row.new_rate),
                change_bps=int(round((Decimal(row.new_rate) - Decimal(row.old_rate)) * 10000)),
                old_comparison_rate_percent=_pct(row.old_comparison_rate),
                new_comparison_rate_percent=_pct(row.new_comparison_rate),
            )
            for row in conn.execute(q)
        ]


@app.get("/trend-products")
def trend_products(brand_id: str, category: str, engine: EngineDep) -> list[dict]:
    """All active offers for this bank, including tiers outside the rankings."""
    r = db.rates.c
    kind = "lending" if category == "RESIDENTIAL_MORTGAGES" else "deposit"
    query = (
        select(db.rates)
        .where(r.active.is_(True), r.brand_id == brand_id, r.category == category, r.kind == kind)
        .order_by(r.product_name, r.rate_type, r.term, r.rate, r.key)
    )
    with engine.connect() as conn:
        return [
            dict(
                key=row.key,
                product=row.product_name,
                rate_type=row.rate_type,
                term=row.term,
                restricted=is_restricted(row.product_name, row.conditions or [], kind=row.kind),
                special=purpose_note(row.product_name, row.tier_name) if kind == "lending" else None,
                purpose=row.loan_purpose,
                repayment=row.repayment_type,
                tier=_tier_label(row),
                rate_percent=_pct(row.rate),
            )
            for row in conn.execute(query)
        ]


def _period_rates(rate, changes, interval):
    """Reconstruct closing rates from changes, bounded by actual tracking dates."""
    brisbane = timezone(timedelta(hours=10))

    def local_day(at):
        return _as_utc(at).astimezone(brisbane).date()

    first, last = local_day(rate.first_seen_at), local_day(rate.last_seen_at)
    end = last
    ends = []
    while end >= first and len(ends) < 12:
        ends.append(end)
        start = end.replace(day=1) if interval == "month" else end - timedelta(days=end.weekday())
        end = start - timedelta(days=1)

    value = rate.rate
    points = []
    for end in ends:
        while changes and local_day(changes[-1].observed_at) > end:
            value = changes.pop().old_rate
        points.append({"date": end, "rate_percent": _pct(value)})
    return points[::-1]


@app.get("/rates/{key}/history")
def rate_history(key: str, engine: EngineDep, interval: Literal["week", "month"] | None = None) -> dict:
    with engine.connect() as conn:
        rate = conn.execute(select(db.rates).where(db.rates.c.key == key)).first()
        if rate is None:
            raise HTTPException(404, "Unknown rate key")
        changes = conn.execute(
            select(db.rate_changes)
            .where(db.rate_changes.c.rate_key == key)
            .order_by(db.rate_changes.c.observed_at, db.rate_changes.c.id)
        )
        if interval:
            return {"key": key, "points": _period_rates(rate, changes.all(), interval)}
        return {
            "key": key,
            "product": rate.product_name,
            "current_rate_percent": _pct(rate.rate),
            "first_seen_at": rate.first_seen_at,
            "active": rate.active,
            "changes": [
                {
                    "observed_at": ch.observed_at,
                    "old_rate_percent": _pct(ch.old_rate),
                    "new_rate_percent": _pct(ch.new_rate),
                }
                for ch in changes
            ],
        }

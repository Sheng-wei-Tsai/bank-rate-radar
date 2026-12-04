"""Turn a CDR product detail into flat, comparable rate records.

One product can carry many rates (variable and fixed, owner-occupied and
investment, principal-and-interest and interest-only, LVR or balance tiers).
Each combination becomes one ``RateRecord`` with a stable ``key``, so the same
rate can be tracked across daily ingests and its changes recorded.
"""

from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation

ISO_DURATION = re.compile(r"^P(?!$)(\d+Y)?(\d+M)?(\d+W)?(\d+D)?(T(?=\d)(\d+H)?(\d+M)?(\d+S)?)?$")


@dataclass(frozen=True)
class RateRecord:
    key: str
    brand_id: str
    product_id: str
    product_name: str
    category: str
    kind: str  # "lending" or "deposit"
    rate_type: str  # VARIABLE, FIXED, BONUS, INTRODUCTORY, ...
    rate: Decimal  # fraction: 0.0659 means 6.59% p.a.
    comparison_rate: Decimal | None
    loan_purpose: str | None
    repayment_type: str | None
    term: str | None  # ISO 8601 duration for fixed and introductory periods, e.g. P1Y
    tier_name: str | None
    tier_unit: str | None
    tier_min: Decimal | None
    tier_max: Decimal | None
    tier_kind: str | None = None  # "LVR", "BALANCE" or "OTHER"; derived, not part of the key
    # The product's eligibility conditions as the bank words them. CDR has no
    # structured "restricted offer" flag (a veterans-only loan is eligibility
    # type OTHER with free text), so these are shown, not interpreted.
    conditions: tuple[str, ...] = ()


def _decimal(value: object) -> Decimal | None:
    if value in (None, ""):
        return None
    try:
        d = Decimal(str(value))
    except InvalidOperation:
        return None
    return d if d.is_finite() else None


def _term(value: object) -> str | None:
    """additionalValue is a duration for FIXED/INTRODUCTORY rates but free text for others."""
    return value if isinstance(value, str) and ISO_DURATION.match(value) else None


LVR_NAME = re.compile(r"\blvr\b|loan[\s-]+to[\s-]+value", re.IGNORECASE)


def tier_kind(name: str | None, unit: str | None) -> str | None:
    """Banks name the same tier differently ("LVR", "LVR up to 70%", "Loan to Value Ratio")."""
    if not name and not unit:
        return None
    if unit == "PERCENT" and name and LVR_NAME.search(name):
        return "LVR"
    if unit == "DOLLAR":
        return "BALANCE"
    return "OTHER"


def _conditions(product: dict) -> tuple[str, ...]:
    out = []
    for e in product.get("eligibility") or []:
        text = " ".join(str(e.get(k) or "").strip() for k in ("additionalValue", "additionalInfo")).strip()
        label = (e.get("eligibilityType") or "OTHER").replace("_", " ").capitalize()
        out.append(f"{label}: {text}"[:300] if text else label)
    return tuple(out)


def _key(*parts: object) -> str:
    raw = "|".join("" if p is None else str(p) for p in parts)
    return hashlib.sha256(raw.encode()).hexdigest()[:24]


def normalise_product(brand_id: str, product: dict) -> tuple[list[RateRecord], list[str]]:
    """Return the product's rate records and any problems found (bad values are skipped, not guessed)."""
    records: list[RateRecord] = []
    problems: list[str] = []
    seen: dict[str, int] = {}
    product_id = product.get("productId", "")
    base = dict(
        brand_id=brand_id,
        product_id=product_id,
        product_name=(product.get("name") or "").strip(),
        category=product.get("productCategory") or "",
    )

    conditions = _conditions(product)
    sources = [("lending", r, r.get("lendingRateType")) for r in product.get("lendingRates") or []]
    sources += [("deposit", r, r.get("depositRateType")) for r in product.get("depositRates") or []]

    for kind, raw, rate_type in sources:
        rate = _decimal(raw.get("rate"))
        if rate is None or rate < 0 or rate > 1:
            problems.append(f"{product_id}: skipped {kind} rate with value {raw.get('rate')!r}")
            continue
        term = _term(raw.get("additionalValue"))
        tiers = raw.get("tiers") or [None]
        for tier in tiers:
            tier = tier or {}
            fields = dict(
                kind=kind,
                rate_type=rate_type or "UNKNOWN",
                loan_purpose=raw.get("loanPurpose"),
                repayment_type=raw.get("repaymentType"),
                term=term,
                tier_name=tier.get("name"),
                tier_unit=tier.get("unitOfMeasure"),
                tier_min=_decimal(tier.get("minimumValue")),
                tier_max=_decimal(tier.get("maximumValue")),
            )
            identity = _key(brand_id, product_id, *fields.values())
            # Two rates can share every identity field (e.g. two BONUS rates with
            # different conditions); number them in the order the bank lists them.
            seen[identity] = seen.get(identity, 0) + 1
            key = identity if seen[identity] == 1 else _key(identity, seen[identity])
            records.append(
                RateRecord(
                    key=key,
                    rate=rate,
                    comparison_rate=_decimal(raw.get("comparisonRate")),
                    tier_kind=tier_kind(fields["tier_name"], fields["tier_unit"]),
                    conditions=conditions,
                    **base,
                    **fields,
                )
            )
    return records, problems

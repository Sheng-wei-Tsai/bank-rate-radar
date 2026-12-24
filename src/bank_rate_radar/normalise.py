"""Turn a CDR product detail into flat, comparable rate records.

One product can carry many rates (variable and fixed, owner-occupied and
investment, principal-and-interest and interest-only, LVR or balance tiers).
Each combination becomes one ``RateRecord`` with a stable ``key``, so the same
rate can be tracked across daily ingests and its changes recorded.
"""

from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation

# Above these, a published rate is a data error, not an offer. Loans (credit cards,
# overdrafts) sit around 20%; no Australian deposit pays near 15%. Traditional Credit
# Union publishes savings rates of 25%, 50% and 100%, which looks like percentages
# entered where fractions belong.
MAX_RATE = {"lending": Decimal("0.5"), "deposit": Decimal("0.15")}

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
    # Product eligibility and rate-specific terms are descriptive, never part of the key.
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


def _rate_conditions(eligibility: tuple[str, ...], raw: dict, tier: dict, rate_type: str) -> tuple[str, ...]:
    out = list(eligibility)
    out.append(str(raw.get("additionalInfo") or "").strip())
    value = raw.get("additionalValue")
    if rate_type == "BONUS" and isinstance(value, str) and not _term(value):
        out.append(value.strip())
    for source in (raw, tier):
        items = source.get("applicabilityConditions") or []
        # Woolworths Team Bank sends one object where the standard has a list.
        for item in [items] if isinstance(items, dict) else items:
            if not isinstance(item, dict):
                continue
            label = (item.get("rateApplicabilityType") or "OTHER").replace("_", " ").capitalize()
            text = " ".join(str(item.get(k) or "").strip() for k in ("additionalValue", "additionalInfo")).strip()
            # Banks often repeat additionalInfo verbatim under OTHER.
            if label == "Other":
                out.append(text)
            else:
                out.append(f"{label}: {text}" if text else label)
    return tuple(dict.fromkeys(line[:300] for line in out if line))


def _key(*parts: object) -> str:
    raw = "|".join("" if p is None else str(p) for p in parts)
    return hashlib.sha256(raw.encode()).hexdigest()[:24]


def normalise_product(brand_id: str, product: dict) -> tuple[list[RateRecord], list[str]]:
    """Return the product's rate records and any problems found (bad values are skipped, not guessed)."""
    records: list[RateRecord] = []
    problems: list[str] = []
    seen: dict[str, int] = {}
    pending: list[tuple[str, tuple[str, Decimal], dict, dict]] = []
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
        if rate is None or rate < 0 or rate > MAX_RATE[kind]:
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
            fields["conditions"] = _rate_conditions(conditions, raw, tier, rate_type)
            # Order of twins below: everything the bank says about the rate except the value.
            described = json.dumps(
                {k: v for k, v in raw.items() if k not in ("rate", "comparisonRate", "tiers")},
                sort_keys=True,
                default=str,
            )
            pending.append((identity, (described, rate), raw, fields))

    # Two rates can share every identity field (e.g. two BONUS rates with different
    # conditions). Number twins in a stable order, never the bank's listing order:
    # some banks reorder their lists between requests, which made twins swap keys
    # and show up as rate changes that never happened.
    keys: dict[int, str] = {}
    for i in sorted(range(len(pending)), key=lambda i: (pending[i][0], pending[i][1])):
        identity = pending[i][0]
        seen[identity] = seen.get(identity, 0) + 1
        keys[i] = identity if seen[identity] == 1 else _key(identity, seen[identity])
    for i, (_, (_, rate), raw, fields) in enumerate(pending):  # output keeps the bank's order
        key = keys[i]
        records.append(
            RateRecord(
                key=key,
                rate=rate,
                comparison_rate=_decimal(raw.get("comparisonRate")),
                tier_kind=tier_kind(fields["tier_name"], fields["tier_unit"]),
                **base,
                **fields,
            )
        )
    return records, problems

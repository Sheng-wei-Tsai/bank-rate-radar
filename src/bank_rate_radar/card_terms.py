"""Daily issuer checks. Only reviewed documents can extend a card's lifetime."""

import asyncio
import hashlib
import json
import logging
import re
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from html.parser import HTMLParser
from typing import Literal

import httpx
from pydantic import BaseModel, Field, model_validator

log = logging.getLogger(__name__)
KEY = "card-terms.json"
BRISBANE = timezone(timedelta(hours=10))
HSBC = "https://www.hsbc.com.au"
PDF = "/content/dam/hsbc/au/docs/accounts/transaction-savings-terms-and-conditions.pdf"
COLES = "https://api.openbanking.secure.coles.com.au/cds-au/v1/banking/products/"
URLS = {
    "page": HSBC + "/accounts/products/everyday-global/",
    "notes": HSBC + "/content/hsbc/au/en_au.dpws-footnotes.json",
    "pdf": HSBC + PDF,
    "zero": "https://open-api.bankwest.com.au/bwpublic/cds-au/v1/banking/products/1fd24bada54f4bcebdac39458c282f35",
    "basic": COLES + "d2f29089-d0ee-44bc-bd6f-05f6419841b7",
    "rewards": COLES + "52d7855f-39b1-4dd4-af37-e1d3d2da67e4",
}
# Reviewed 25 Dec 2026. Never learn pins from a scheduled response.
PINS = {
    "page": "1c06f9bcb79d832a2f82d46c178f60ca60bad4667062ed5ec3eb752953d36734",
    "notes": "7e35f51edde90b1053ab8f0f9e0bb9a2faa2f8876919f33b70a4251704205f22",
    "zero": "dd91ff356ebfa309462fdf851cbc88c0921232af62c6fb6c5b8dd7e5f9e86138",
    "basic": "e3cdb041a1d1d3aa791cd82fcdd3ed2ef2df28f3a2bac5edfa5da72580d73282",
    "rewards": "092afa46df49de7866129724d1d6c51959336b02866cc1f806b45466b4013621",
    "pdf": "fd53800d8d23b7bae0e89fdc927a4c986341448614d2f8dbeaec43f9c25c3865",
}
BASE = {"hsbc": (0, 0), "zero": (0, 0), "rewards": (99, 3), "basic": (0, 3)}


def today():
    return datetime.now(BRISBANE).date()


class State(BaseModel):
    verified: date
    attempted: date | None = None
    status: Literal["manual", "verified", "unavailable", "conflict"] = "manual"
    fee: float = Field(ge=0, le=1000, strict=True)
    fx: float = Field(ge=0, le=10, strict=True)

    @model_validator(mode="after")
    def chronology(self):
        if (self.status == "manual") != (self.attempted is None):
            raise ValueError("missing attempt")
        if self.attempted and not self.verified <= self.attempted <= today():
            raise ValueError("invalid dates")
        if self.status == "verified" and self.attempted != self.verified:
            raise ValueError("inconsistent verification")
        return self


def initial():
    return {k: State(verified=date(2026, 12, 25), fee=f, fx=x) for k, (f, x) in BASE.items()}


def read(s3, bucket):
    raw = json.loads(s3.get_object(Bucket=bucket, Key=KEY)["Body"].read())
    states = {}
    for key, (fee, fx) in BASE.items():
        try:
            row = State.model_validate(raw[key])
            if row.fee == fee and (key == "zero" or row.fx == fx):
                states[key] = row
        except (KeyError, TypeError, ValueError):
            log.warning("Invalid stored card %s", key)
    return states


class Page(HTMLParser):
    def __init__(self):
        super().__init__()
        self.main = False
        self.parts = []
        self.terms = False

    def handle_data(self, data):
        if self.main and not self.cdata_elem:
            self.parts.append(data)

    def handle_starttag(self, tag, attrs):
        if tag == "main":
            self.main = True
        if self.main and tag == "a" and dict(attrs).get("href") == PDF:
            self.terms = True

    def handle_endtag(self, tag):
        if tag == "main":
            self.main = False


def digest(data):
    if not isinstance(data, bytes):
        data = json.dumps(data, sort_keys=True).encode()
    return hashlib.sha256(data).hexdigest()


def hsbc_evidence(key, body):
    if key == "pdf":
        # Full contract, including pp. 10-12 (eligibility, exclusions and limits).
        return digest(body) if body.startswith(b"%PDF-") and b"%%EOF" in body[-128:] else None
    if key == "notes":
        notes = json.loads(body)
        return digest([notes[k] for k in ("accounts-2percent-cashback", "everyday-extras")])
    page = Page()
    page.feed(body.decode())
    text = " ".join(" ".join(page.parts).split())
    if "Everyday Global Account" in text and "Monthly account fee" in text and "Transaction fee" in text:
        return digest([text, page.terms])


FREE = {
    "featureType": "OTHER",
    "additionalInfo": "No foreign transaction fees or overseas ATM fees apply.",
    "additionalInfoUri": "https://www.bankwest.com.au/credit-cards/no-annual-fee",
}


def cdr_evidence(key, body):
    data = json.loads(body)["data"]
    # Pin the exact product, eligibility, conditions and complete fee schedule.
    # Lending interest and art are outside the purchase calculator.
    for field in ("lastUpdated", "cardArt", "lendingRates"):
        data.pop(field, None)
    fx = BASE[key][1]
    if key == "zero":
        rates = [f for f in data["fees"] if f["name"] == "Foreign Transaction Fee"]
        if len(rates) != 1:
            return "", None
        rate = rates[0]["rateBased"].pop("rate")
        if not isinstance(rate, str) or not re.fullmatch(r"0(?:\.\d{1,4})?", rate):
            return "", None
        fx = float(Decimal(rate) * 100)
        # A nonzero rate is safe only if the explicit waiver has also gone.
        if fx == 0:
            if FREE not in data["features"]:
                return "", None
            data["features"].remove(FREE)
        elif fx > 10 or FREE in data["features"]:
            return "", None
    return digest(data), fx


async def fetch(client, key):
    headers = {"x-v": "8", "x-min-v": "1"} if key in BASE else {}
    try:
        async with asyncio.timeout(10), client.stream("GET", URLS[key], headers=headers) as response:
            if response.status_code != 200:
                return None
            body = bytearray()
            async for chunk in response.aiter_bytes():
                body.extend(chunk)
                if len(body) > 2_000_000:
                    return None
            return bytes(body)
    except (TimeoutError, httpx.HTTPError):
        return None


def check(card, documents):
    if card == "hsbc":
        complete = True
        for key in ("page", "notes", "pdf"):
            try:
                pin = hsbc_evidence(key, documents[key]) if isinstance(documents[key], bytes) else None
            except (ValueError, KeyError, TypeError):
                pin = None
            if pin and pin != PINS[key]:
                return "conflict", None
            complete &= bool(pin)
        return ("verified", 0) if complete else ("unavailable", None)
    if isinstance(documents[card], bytes) and documents[card]:
        try:
            pin, fx = cdr_evidence(card, documents[card])
        except (KeyError, TypeError, AttributeError):
            # A changed fee schema cannot be interpreted as an unchanged price.
            return "conflict", None
        except ValueError:
            return "unavailable", None
        if pin != PINS[card]:
            return "conflict", None
        if card == "zero":
            return "verified", fx
        # Coles CDR can veto changed fees, never certify earn or redemption rules.
    return "unavailable", None


async def refresh(previous, transport=None):
    async with httpx.AsyncClient(timeout=6, transport=transport) as client:
        documents = dict(
            zip(URLS, await asyncio.gather(*(fetch(client, k) for k in URLS), return_exceptions=True), strict=True)
        )
    result = {}
    day = today()
    for key, (fee, _) in BASE.items():
        old = previous.get(key)
        try:
            status, fx = check(key, documents)
        except Exception:
            log.warning("Incomplete issuer data for %s", key, exc_info=True)
            status, fx = "unavailable", None
        if status == "verified":
            result[key] = State(verified=day, attempted=day, status=status, fee=fee, fx=fx)
        elif old:
            if old.status == "conflict":
                status = "conflict"
            result[key] = old.model_copy(update={"status": status, "attempted": day})
    return result

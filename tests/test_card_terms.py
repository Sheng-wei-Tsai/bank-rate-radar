"""Offline issuer snapshots. Zero is the 25 Dec CDR less art, timestamps and lending rates."""

import json
from datetime import date

import httpx
import pytest
from conftest import load

from bank_rate_radar import card_terms as terms

DAY = date(2027, 1, 24)


@pytest.fixture
def sources(monkeypatch):
    monkeypatch.setattr(terms, "today", lambda: DAY)
    data = {
        "zero": json.dumps(load("zero-platinum.json")).encode(),
        "page": (
            b"<main>Everyday Global Account Monthly account fee $0 Transaction fee $0 "
            + f'<a href="{terms.PDF}">Terms</a></main>'.encode()
        ),
        "notes": b'{"accounts-2percent-cashback":"2% capped at $50","everyday-extras":"deposit $2000"}',
        "pdf": b"%PDF-1.7\nwhole taps under $100 only\n%%EOF",
        "rewards": b'{"data":{"fees":[{"annual":99}]}}',
        "basic": 403,
    }
    for k in ("page", "notes", "pdf"):
        monkeypatch.setitem(terms.PINS, k, terms.hsbc_evidence(k, data[k]))
    monkeypatch.setitem(terms.PINS, "rewards", terms.cdr_evidence("rewards", data["rewards"])[0])
    return data


def transport(sources):
    def respond(request):
        k = next(k for k, v in terms.URLS.items() if v == str(request.url))
        value = sources[k]
        if value is None:
            raise httpx.ReadTimeout("issuer offline")
        if isinstance(value, int):
            return httpx.Response(value, headers={"Location": "https://invalid.example/"})
        return httpx.Response(200, content=value)

    return httpx.MockTransport(respond)


async def test_renew_only_complete_reviews(sources):
    old = terms.initial()
    result = await terms.refresh(old, transport(sources))
    for k in ("hsbc", "zero"):
        assert result[k].verified == DAY and result[k].status == "verified"
    for k in ("rewards", "basic"):
        assert result[k].attempted == DAY and result[k].status == "unavailable"
        assert result[k].verified == old[k].verified


@pytest.mark.parametrize("value", [None, 302, 403, b"<html>JS shell</html>", b"x" * 2_000_001])
async def test_failure_isolated(sources, value):
    sources["page"] = value
    result = await terms.refresh(terms.initial(), transport(sources))
    assert result["hsbc"].status == "unavailable" and result["zero"].status == "verified"


async def test_conflicts_survive_later_outage(sources):
    sources["notes"] = sources["notes"].replace(b"2000", b"3000")
    sources["pdf"] = None
    sources["rewards"] = sources["rewards"].replace(b"99", b"199")
    result = await terms.refresh(terms.initial(), transport(sources))
    sources.update(notes=403, rewards=None)
    retry = await terms.refresh(result, transport(sources))
    for key in ("hsbc", "rewards"):
        assert retry[key].status == result[key].status == "conflict"
        assert retry[key].verified == date(2026, 12, 25)


@pytest.mark.parametrize(
    "key,before,after", [("page", b"$0", b"$5"), ("pdf", b"$100", b"$90"), ("notes", b"$50", b"$10")]
)
async def test_changed_hsbc_terms(sources, key, before, after):
    sources[key] = sources[key].replace(before, after)
    assert (await terms.refresh(terms.initial(), transport(sources)))["hsbc"].status == "conflict"


async def test_only_unambiguous_fee_change_and_no_rollback(sources):
    data = json.loads(sources["zero"])["data"]
    fee = next(f for f in data["fees"] if f["name"] == "Foreign Transaction Fee")
    fee["rateBased"]["rate"] = "0.025"

    def run():
        sources["zero"] = json.dumps({"data": data}).encode()
        return terms.refresh(terms.initial(), transport(sources))

    assert (await run())["zero"].status == "conflict"  # waiver still present
    data["features"].remove(terms.FREE)
    result = await run()
    assert result["zero"].fx == 2.5 and result["zero"].status == "verified"
    sources["zero"] = None
    retry = await terms.refresh(result, transport(sources))
    assert retry["zero"].fx == 2.5 and retry["zero"].status == "unavailable"
    data["fees"].append(fee)
    assert (await run())["zero"].status == "conflict"
    data["fees"].pop()
    fee["discounts"] = [{"amount": "1.00"}]
    assert (await run())["zero"].status == "conflict"

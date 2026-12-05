"""Real Register and bank quirks found by running --all against every bank (5 Dec 2026)."""

import httpx
from conftest import load
from test_ingest_and_api import REGISTER, fake_cdr

from bank_rate_radar.config import Settings
from bank_rate_radar.ingest import run


def registry_with_interim_brand() -> dict:
    """Two real Register entries (RACQ, Traditional Credit Union) have only an interimId."""
    registry = load("register_brands.json")
    racq = {k: v for k, v in registry["data"][0].items() if k not in ("dataHolderBrandId", "abn", "acn")}
    racq.update(
        brandName="RACQ", interimId="ff5f02ce-3a42-416b-a686-6c2da48d0501", publicBaseUri="https://racq.example"
    )
    registry["data"].append(racq)
    return registry


async def test_brand_with_only_an_interim_id_is_ingested_not_crashed(engine):
    cdr = fake_cdr()
    registry = registry_with_interim_brand()

    async def handler(req: httpx.Request) -> httpx.Response:
        if req.url.host == "register.example":
            return httpx.Response(200, json=registry)
        return await cdr._transport.handle_async_request(req)

    settings = Settings(register_url=REGISTER, retry_backoff_seconds=0)
    http = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    reports = {r.brand: r for r in await run(engine, settings, None, ("RESIDENTIAL_MORTGAGES",), http=http)}

    assert reports["CommBank"].error is None and reports["CommBank"].new == 6
    assert "RACQ" in reports  # read like any other bank (here it is down, so it records an error)


async def test_unexpected_error_at_one_bank_does_not_stop_the_others(engine):
    cdr = fake_cdr()

    async def handler(req: httpx.Request) -> httpx.Response:
        if req.url.host == "digital-api.westpac.com.au":
            return httpx.Response(200, content=b"<html>not json</html>")  # a bank serving garbage
        return await cdr._transport.handle_async_request(req)

    settings = Settings(register_url=REGISTER, retry_backoff_seconds=0)
    http = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    reports = {
        r.brand: r for r in await run(engine, settings, ["CommBank", "Westpac"], ("RESIDENTIAL_MORTGAGES",), http=http)
    }

    assert reports["CommBank"].error is None
    assert reports["Westpac"].error


async def test_products_from_another_category_are_not_stored_twice(engine):
    """AMP's real API lists home loans under TERM_DEPOSITS too; that used to crash the bank's ingest."""
    cdr = fake_cdr()

    async def handler(req: httpx.Request) -> httpx.Response:
        return await cdr._transport.handle_async_request(req)  # same listing for every category

    settings = Settings(register_url=REGISTER, retry_backoff_seconds=0)
    http = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    categories = ("RESIDENTIAL_MORTGAGES", "TERM_DEPOSITS")
    reports = {r.brand: r for r in await run(engine, settings, ["CommBank"], categories, http=http)}

    assert reports["CommBank"].error is None
    assert reports["CommBank"].new == 6  # stored once, under the product's own category


def test_twin_rates_keep_their_keys_when_the_bank_reorders_them():
    """MoveBank lists two otherwise identical fixed rates in a different order on each request."""
    from bank_rate_radar.normalise import normalise_product

    twin = {"lendingRateType": "FIXED", "loanPurpose": "INVESTMENT", "repaymentType": "INTEREST_ONLY"}
    a = {**twin, "rate": "0.0684", "additionalInfo": "Package"}
    b = {**twin, "rate": "0.0694", "additionalInfo": "Basic"}
    product = {"productId": "p1", "name": "Investor IO", "productCategory": "RESIDENTIAL_MORTGAGES"}

    first, _ = normalise_product("mb", {**product, "lendingRates": [a, b]})
    second, _ = normalise_product("mb", {**product, "lendingRates": [b, a]})

    assert {r.key: r.rate for r in first} == {r.key: r.rate for r in second}

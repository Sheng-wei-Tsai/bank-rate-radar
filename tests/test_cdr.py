import httpx
import pytest

from bank_rate_radar.cdr import CdrClient, CdrError, UnsupportedVersion

BASE = "https://bank.example"
DETAIL = f"{BASE}/cds-au/v1/banking/products/p1"


def client_for(handler) -> tuple[CdrClient, list[httpx.Request]]:
    seen: list[httpx.Request] = []

    def record(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return handler(request)

    http = httpx.AsyncClient(transport=httpx.MockTransport(record))
    return CdrClient(http, backoff_seconds=0), seen


async def test_406_retries_with_the_version_the_bank_names_and_remembers_it():
    # CommBank's product detail only serves v7 and says so in the 406's x-v header.
    def handler(req):
        if req.headers["x-v"] == "7":
            return httpx.Response(200, headers={"x-v": "7"}, json={"data": {"productId": "p1"}})
        return httpx.Response(406, headers={"x-v": "7"}, json={"errors": [{"code": "UnsupportedVersion"}]})

    client, seen = client_for(handler)
    client.max_version = 6
    assert (await client.product(BASE, "p1"))["productId"] == "p1"
    assert [r.headers["x-v"] for r in seen] == ["6", "7"]

    # Next product on the same endpoint goes straight to v7.
    await client.product(BASE, "p2")
    assert seen[-1].headers["x-v"] == "7"
    assert client.negotiated[("bank.example", "products:detail")] == 7


async def test_406_without_an_offer_raises():
    client, _ = client_for(lambda req: httpx.Response(406, json={}))
    with pytest.raises(UnsupportedVersion):
        await client.get_json(DETAIL)


async def test_retries_transient_errors_then_succeeds():
    calls = iter([503, 429, 200])

    def handler(req):
        code = next(calls)
        return httpx.Response(code, headers={"x-v": "5"}, json={"data": {"ok": True}} if code == 200 else {})

    client, seen = client_for(handler)
    assert (await client.get_json(DETAIL))["data"]["ok"] is True
    assert len(seen) == 3


async def test_gives_up_after_retries():
    client, seen = client_for(lambda req: httpx.Response(503))
    with pytest.raises(CdrError):
        await client.get_json(DETAIL)
    assert len(seen) == client.retries + 1


async def test_paging_follows_links_next():
    def handler(req):
        if req.url.params.get("page") == "2":
            return httpx.Response(200, json={"data": {"products": [{"productId": "b"}]}, "links": {}})
        return httpx.Response(
            200,
            json={
                "data": {"products": [{"productId": "a"}]},
                "links": {"next": f"{BASE}/cds-au/v1/banking/products?page=2"},
            },
        )

    client, seen = client_for(handler)
    products = await client.products(BASE, "RESIDENTIAL_MORTGAGES")
    assert [p["productId"] for p in products] == ["a", "b"]
    assert seen[0].url.params["product-category"] == "RESIDENTIAL_MORTGAGES"

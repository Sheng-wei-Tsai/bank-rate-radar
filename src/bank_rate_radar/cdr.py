"""Client for the public (unauthenticated) Consumer Data Right banking APIs.

Two things make these APIs awkward to consume across 100+ banks:

* Version negotiation. Each bank supports its own set of endpoint versions
  (``x-v``). Some answer a range request (``x-v`` + ``x-min-v``) with the best
  version they support; others reject anything outside their single version
  with 406 and name the version they do support in the response's ``x-v``
  header. The client handles both and remembers the version per host and
  endpoint, so later calls skip the extra round trip.
* Paging. List endpoints page with ``links.next`` absolute URLs.

Transient failures (429 and 5xx) are retried with backoff; ``Retry-After`` is
honoured when present.
"""

from __future__ import annotations

import asyncio
import re
from collections.abc import AsyncIterator
from dataclasses import dataclass, field
from typing import Any

import httpx

PRODUCTS_PATH = "/cds-au/v1/banking/products"
RETRYABLE = {429, 500, 502, 503, 504}
MAX_PAGES = 50


class CdrError(Exception):
    """A CDR endpoint could not be read."""


class UnsupportedVersion(CdrError):
    def __init__(self, url: str, requested: str, offered: str | None):
        super().__init__(f"{url}: no common version (asked {requested}, server offered {offered or 'nothing'})")
        self.offered = offered


def _endpoint(url: str) -> str:
    """Group URLs by endpoint shape so versions are cached per endpoint, not per product id."""
    path = httpx.URL(url).path
    if path.rstrip("/").endswith(PRODUCTS_PATH):
        return "products:list"
    if PRODUCTS_PATH + "/" in path:
        return "products:detail"
    return path


@dataclass
class CdrClient:
    http: httpx.AsyncClient
    max_version: int = 8
    min_version: int = 1
    retries: int = 3
    backoff_seconds: float = 1.0
    negotiated: dict[tuple[str, str], int] = field(default_factory=dict)

    async def get_json(self, url: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
        key = (httpx.URL(url).host, _endpoint(url))
        known = self.negotiated.get(key)
        headers = {"x-v": str(known)} if known else {"x-v": str(self.max_version), "x-min-v": str(self.min_version)}
        retried_version = False
        attempt = 0
        while True:
            try:
                resp = await self.http.get(url, params=params, headers=headers)
            except httpx.TransportError as exc:
                if attempt >= self.retries:
                    raise CdrError(f"{url}: {exc!r}") from exc
                await self._sleep(attempt, None)
                attempt += 1
                continue

            if resp.status_code == 406:
                offered = resp.headers.get("x-v")
                if offered and offered.isdigit() and not retried_version:
                    headers = {"x-v": offered}
                    retried_version = True
                    continue
                raise UnsupportedVersion(url, headers["x-v"], offered)

            if resp.status_code in RETRYABLE and attempt < self.retries:
                await self._sleep(attempt, resp.headers.get("retry-after"))
                attempt += 1
                continue

            if resp.status_code >= 400:
                raise CdrError(f"{url}: HTTP {resp.status_code}")

            served = resp.headers.get("x-v", "")
            self.negotiated[key] = int(served) if served.isdigit() else int(headers["x-v"])
            return resp.json()

    async def _sleep(self, attempt: int, retry_after: str | None) -> None:
        delay = self.backoff_seconds * (2**attempt)
        if retry_after and re.fullmatch(r"\d+", retry_after):
            delay = max(delay, min(int(retry_after), 60))
        await asyncio.sleep(delay)

    async def paged(self, url: str, params: dict[str, Any] | None, items_key: str | None) -> AsyncIterator[dict]:
        """Yield items from every page, following links.next."""
        next_url: str | None = url
        page = 0
        while next_url and page < MAX_PAGES:
            body = await self.get_json(next_url, params if page == 0 else None)
            data = body.get("data", {})
            items = data.get(items_key, []) if items_key else data
            for item in items:
                yield item
            next_url = (body.get("links") or {}).get("next")
            page += 1

    async def brands(self, register_url: str) -> list[dict]:
        return [b async for b in self.paged(register_url, None, None)]

    async def products(self, base_uri: str, category: str) -> list[dict]:
        url = base_uri.rstrip("/") + PRODUCTS_PATH
        params = {"product-category": category, "page-size": 100}
        return [p async for p in self.paged(url, params, "products")]

    async def product(self, base_uri: str, product_id: str) -> dict:
        url = f"{base_uri.rstrip('/')}{PRODUCTS_PATH}/{product_id}"
        return (await self.get_json(url)).get("data", {})

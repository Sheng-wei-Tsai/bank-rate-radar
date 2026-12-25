"""AWS Lambda entry points.

The cheap deployment: no database server. The whole database is one SQLite
file in S3 (a few MB for every Australian bank).

- ``ingest_handler`` runs once a day: download the file, ingest, upload it.
- ``api_handler`` serves the FastAPI app through a Lambda function URL. It keeps
  a read-only copy in /tmp and re-downloads only when the S3 object changes.

Only one writer exists (the daily ingest, retries off), so there is no write
contention to manage. boto3 is provided by the Lambda runtime.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import tempfile
import time
from dataclasses import asdict
from pathlib import Path
from typing import Any

from fastapi import HTTPException
from sqlalchemy.engine import Engine

from . import card_terms, db
from .config import DEFAULT_CATEGORIES, get_settings
from .ingest import run

log = logging.getLogger("radar.aws")
logging.getLogger().setLevel(logging.INFO)

# Leave this much of the Lambda timeout to upload whatever was ingested.
UPLOAD_RESERVE_SECONDS = 60


def _missing(exc: Exception) -> bool:
    code = getattr(exc, "response", {}).get("Error", {}).get("Code")
    return code in ("404", "NoSuchKey", "NotFound")


def _s3():
    import boto3

    return boto3.client("s3")


def _scratch(name: str) -> Path:
    """A file in the temp dir: /tmp on Lambda, private to this execution environment."""
    return Path(tempfile.gettempdir()) / name


def _location() -> tuple[str, str]:
    return os.environ["RADAR_BUCKET"], os.environ.get("RADAR_DB_KEY", "radar.db")


# --- ingest -----------------------------------------------------------------


def ingest(
    s3,
    bucket: str,
    key: str,
    path: Path,
    brand_names: list[str] | None,
    time_budget: float,
    categories: tuple[str, ...] = DEFAULT_CATEGORIES,
    **run_kw,
) -> dict:
    """Download the database (if any), ingest into it, upload it. Returns a summary."""
    path.unlink(missing_ok=True)
    try:
        s3.download_file(bucket, key, str(path))
    except Exception as exc:
        if not _missing(exc):
            raise
        log.info("no database in s3://%s/%s yet: starting a new one", bucket, key)

    settings = get_settings().model_copy(update={"database_url": f"sqlite:///{path}"})
    engine = db.make_engine(settings.database_url)
    timed_out = False
    reports = []
    try:
        reports = asyncio.run(asyncio.wait_for(run(engine, settings, brand_names, categories, **run_kw), time_budget))
    except TimeoutError:
        # Each category is committed as it finishes, so what was read is still worth keeping.
        timed_out = True
        log.warning("ingest stopped after %.0fs; uploading what was stored", time_budget)
    finally:
        engine.dispose()

    s3.upload_file(str(path), bucket, key)
    failed = [r.brand for r in reports if r.error]
    summary = {
        "brands": len(reports),
        "failed": failed,
        "rates": sum(r.rates for r in reports),
        "new": sum(r.new for r in reports),
        "changed": sum(r.changed for r in reports),
        "withdrawn": sum(r.withdrawn for r in reports),
        "timed_out": timed_out,
    }
    log.info("ingest summary %s", summary)
    for r in reports:
        if r.error:
            log.warning("brand failed %s", asdict(r))
    return summary


def refresh_cards(s3, bucket):
    try:
        previous = card_terms.read(s3, bucket)
    except Exception as exc:
        if not _missing(exc) or exc.response.get("ResponseMetadata", {}).get("HTTPHeaders", {}).get(
            "x-amz-delete-marker"
        ):
            raise
        previous = card_terms.initial()
    states = asyncio.run(card_terms.refresh(previous))
    body = json.dumps({k: v.model_dump(mode="json") for k, v in states.items()})
    s3.put_object(Bucket=bucket, Key=card_terms.KEY, Body=body.encode(), ContentType="application/json")
    log.info("card terms %s", body)


def ingest_handler(event: dict, context: Any) -> dict:
    bucket, key = _location()
    names = [n.strip() for n in os.environ.get("RADAR_BRANDS", "").split(",") if n.strip()] or None
    s3 = _s3()
    try:
        refresh_cards(s3, bucket)
    except Exception:
        log.exception("Could not refresh card terms")
    budget = context.get_remaining_time_in_millis() / 1000 - UPLOAD_RESERVE_SECONDS
    return ingest(s3, bucket, key, _scratch("radar.db"), names, budget)


# --- API --------------------------------------------------------------------


class Snapshot:
    """A local read-only copy of the S3 database, refreshed when the object changes."""

    def __init__(self, s3, bucket: str, key: str, path: Path, check_every: float = 300.0):
        self.s3, self.bucket, self.key, self.path = s3, bucket, key, path
        self.check_every = check_every
        self._etag: str | None = None
        self._checked = float("-inf")
        self._engine: Engine | None = None

    def engine(self) -> Engine:
        now = time.monotonic()
        if self._engine is None or now - self._checked >= self.check_every:
            self._refresh()
            self._checked = now
        if self._engine is None:
            raise HTTPException(503, "No data yet: the first daily ingest has not run")
        return self._engine

    def _refresh(self) -> None:
        try:
            etag = self.s3.head_object(Bucket=self.bucket, Key=self.key)["ETag"]
        except Exception as exc:
            if _missing(exc):
                return
            if self._engine is not None:
                log.warning("s3 check failed, serving the copy we have: %s", exc)
                return
            raise
        if etag == self._etag:
            return
        tmp = self.path.with_suffix(".download")
        self.s3.download_file(self.bucket, self.key, str(tmp))
        tmp.replace(self.path)
        if self._engine is not None:
            self._engine.dispose()  # pooled connections still point at the old file
        self._engine = db.make_engine(f"sqlite:///file:{self.path}?mode=ro&uri=true")
        self._etag = etag
        log.info("loaded database version %s", etag)


def build_api_handler(snapshot: Snapshot):
    from mangum import Mangum

    from .api import app, get_card_states, get_engine

    def card_states():
        try:
            return card_terms.read(snapshot.s3, snapshot.bucket)
        except Exception as exc:
            raise HTTPException(503, "Card checks unavailable", headers={"Cache-Control": "no-store"}) from exc

    app.dependency_overrides[get_card_states] = card_states

    app.dependency_overrides[get_engine] = snapshot.engine
    mangum = Mangum(app, lifespan="off")
    loop = asyncio.new_event_loop()

    def handle(event: dict, context: Any) -> dict:
        # Mangum asks for the current loop on every request; asyncio.run elsewhere
        # in the same process (tests, local runs) leaves none set.
        asyncio.set_event_loop(loop)
        return mangum(event, context)

    return handle


_api = None


def api_handler(event: dict, context: Any) -> dict:
    global _api
    if _api is None:
        bucket, key = _location()
        _api = build_api_handler(Snapshot(_s3(), bucket, key, _scratch("radar-ro.db")))
    return _api(event, context)

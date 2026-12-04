"""Shared test helpers.

Fixtures in tests/fixtures/ are real public responses from the CDR APIs
(CommBank, ING and the CDR Register), saved on 5 Dec 2026, so the normaliser
is tested against what banks actually send.
"""

import json
import os
from pathlib import Path

import pytest
from sqlalchemy import create_engine
from sqlalchemy.pool import StaticPool

from bank_rate_radar import db

FIXTURES = Path(__file__).parent / "fixtures"


def load(name: str) -> dict:
    return json.loads((FIXTURES / name).read_text())


@pytest.fixture
def engine():
    """In-memory SQLite by default; real Postgres when RADAR_TEST_DATABASE_URL is set (CI does this)."""
    url = os.environ.get("RADAR_TEST_DATABASE_URL")
    if url:
        eng = create_engine(url)
        db.metadata.drop_all(eng)
    else:
        # One shared in-memory connection, so every engine.connect() sees the same data.
        eng = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    db.create_schema(eng)
    with eng.begin() as conn:
        db.upsert_brand(conn, "cba", "CommBank", "https://api.commbank.com.au/public")
        db.upsert_brand(conn, "ing", "ING", "https://id.ob.ing.com.au")
    yield eng
    eng.dispose()

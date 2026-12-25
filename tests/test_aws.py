"""The Lambda deployment: SQLite in S3 (moto), ingest from the fake CDR, serve through Mangum."""

import json

import boto3
import pytest
from moto import mock_aws
from test_ingest_and_api import REGISTER, fake_cdr

from bank_rate_radar import aws
from bank_rate_radar.api import app, get_card_states, get_engine
from bank_rate_radar.config import get_settings

BUCKET, KEY = "radar-test", "radar.db"


@pytest.fixture
def s3(monkeypatch):
    monkeypatch.setenv("AWS_DEFAULT_REGION", "ap-southeast-2")
    monkeypatch.setenv("RADAR_REGISTER_URL", REGISTER)
    monkeypatch.setenv("RADAR_RETRY_BACKOFF_SECONDS", "0")
    get_settings.cache_clear()
    with mock_aws():
        client = boto3.client("s3", region_name="ap-southeast-2")
        client.create_bucket(Bucket=BUCKET, CreateBucketConfiguration={"LocationConstraint": "ap-southeast-2"})
        yield client
    get_settings.cache_clear()
    app.dependency_overrides.pop(get_engine, None)
    app.dependency_overrides.pop(get_card_states, None)


def run_ingest(s3, tmp_path, **kw):
    return aws.ingest(
        s3, BUCKET, KEY, tmp_path / "w.db", ["CommBank", "Westpac"], 60, ("RESIDENTIAL_MORTGAGES",), http=fake_cdr(**kw)
    )


def url_event(path: str, query: str = "") -> dict:
    """A Lambda function URL request (payload format 2.0)."""
    return {
        "version": "2.0",
        "routeKey": "$default",
        "rawPath": path,
        "rawQueryString": query,
        "headers": {"host": "example.lambda-url.ap-southeast-2.on.aws"},
        "requestContext": {
            "http": {"method": "GET", "path": path, "protocol": "HTTP/1.1", "sourceIp": "1.2.3.4"},
            "domainName": "example.lambda-url.ap-southeast-2.on.aws",
            "stage": "$default",
        },
        "isBase64Encoded": False,
    }


def test_first_ingest_creates_the_database_in_s3(s3, tmp_path):
    summary = run_ingest(s3, tmp_path)
    assert summary["new"] == 6
    assert summary["failed"] == ["Westpac"]
    assert not summary["timed_out"]
    assert s3.head_object(Bucket=BUCKET, Key=KEY)["ContentLength"] > 0


def test_later_ingest_starts_from_the_stored_database(s3, tmp_path):
    run_ingest(s3, tmp_path)
    summary = run_ingest(s3, tmp_path, detail_rate="0.0634")
    assert summary["new"] == 0 and summary["changed"] == 1


def test_api_returns_503_until_the_first_ingest(s3, tmp_path):
    handler = aws.build_api_handler(aws.Snapshot(s3, BUCKET, KEY, tmp_path / "ro.db"))
    res = handler(url_event("/rates"), None)
    assert res["statusCode"] == 503


def test_api_serves_rates_and_picks_up_a_new_database_version(s3, tmp_path):
    snapshot = aws.Snapshot(s3, BUCKET, KEY, tmp_path / "ro.db", check_every=0)
    handler = aws.build_api_handler(snapshot)
    run_ingest(s3, tmp_path)

    res = handler(url_event("/rates", "rate_type=VARIABLE&limit=1"), None)
    assert res["statusCode"] == 200
    assert len(json.loads(res["body"])) == 1

    run_ingest(s3, tmp_path, detail_rate="0.0634")
    res = handler(url_event("/changes", "days=1"), None)
    changes = json.loads(res["body"])
    assert len(changes) == 1 and changes[0]["new_rate_percent"] == 6.34


def test_api_keeps_serving_its_copy_if_s3_is_unreachable(s3, tmp_path):
    snapshot = aws.Snapshot(s3, BUCKET, KEY, tmp_path / "ro.db", check_every=0)
    handler = aws.build_api_handler(snapshot)
    run_ingest(s3, tmp_path)
    assert handler(url_event("/health"), None)["statusCode"] == 200

    def boom(**_):
        raise ConnectionError("s3 down")

    snapshot.s3 = type("Down", (), {"head_object": staticmethod(boom)})()
    assert handler(url_event("/health"), None)["statusCode"] == 200


def test_daily_card_object_and_no_api_resurrection(s3, monkeypatch, tmp_path):
    from fastapi.testclient import TestClient

    from bank_rate_radar import card_terms

    aws.build_api_handler(aws.Snapshot(s3, BUCKET, KEY, tmp_path / "ro.db"))

    async def offline(client, key):
        return None

    monkeypatch.setattr(card_terms, "fetch", offline)
    client = TestClient(app)
    assert client.get("/card-terms").status_code == 503
    aws.refresh_cards(s3, BUCKET)
    response = client.get("/card-terms")
    assert response.headers["cache-control"] == "no-store"
    data = response.json()
    assert data["zero"]["status"] == "unavailable"
    data["zero"]["status"] = "conflict"
    data["basic"]["verified"] = "invalid"
    s3.put_object(Bucket=BUCKET, Key=card_terms.KEY, Body=json.dumps(data))
    aws.refresh_cards(s3, BUCKET)
    data = client.get("/card-terms").json()
    assert "basic" not in data and data["zero"]["status"] == "conflict"
    s3.put_object(Bucket=BUCKET, Key=card_terms.KEY, Body=b"corrupt")
    assert client.get("/card-terms").status_code == 503

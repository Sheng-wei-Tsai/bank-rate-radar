"""Offline interview demo. Both offers and all values are fictional."""

from datetime import UTC, datetime

from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.pool import StaticPool

from bank_rate_radar import db
from bank_rate_radar.api import app, get_engine
from bank_rate_radar.normalise import normalise_product


def main():
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    db.create_schema(engine)
    cat = "RESIDENTIAL_MORTGAGES"
    with engine.begin() as c:
        db.upsert_brand(c, "test", "Example", "https://example.org")
        records = []
        for name, rate in [
            ("Momentum Home Loan 60LVR - Owner Occupied", "0.05"),
            ("Home Loan 60-80LVR - Owner Occupied", "0.06"),
        ]:
            rows, _ = normalise_product(
                "test",
                dict(
                    productId=rate,
                    name=name,
                    productCategory=cat,
                    lendingRates=[
                        dict(
                            lendingRateType="VARIABLE",
                            rate=rate,
                            loanPurpose="OWNER_OCCUPIED",
                            repaymentType="PRINCIPAL_AND_INTEREST",
                        )
                    ],
                ),
            )
            records.extend(rows)
        db.store_rates(c, "test", cat, records, datetime.now(UTC))
    app.dependency_overrides[get_engine] = lambda: engine
    try:
        with TestClient(app) as client:
            for lvr in (0.6, 0.8):
                response = client.get("/rates", params={"lvr": lvr, "limit": 1})
                response.raise_for_status()
                offer = response.json()[0]
                print(f"{lvr:.0%} LVR | {offer['rate_percent']:.2f}% | {offer['product']}")
    finally:
        app.dependency_overrides.pop(get_engine)
        engine.dispose()


if __name__ == "__main__":
    main()

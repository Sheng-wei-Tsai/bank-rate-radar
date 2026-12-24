"""End to end: a fake CDR (serving real saved responses) -> ingest -> API."""

import httpx
from conftest import load
from fastapi.testclient import TestClient
from sqlalchemy import select

from bank_rate_radar import db
from bank_rate_radar.api import app, get_engine
from bank_rate_radar.config import Settings
from bank_rate_radar.ingest import run

REGISTER = "https://register.example/brands/summary"
CBA = "api.commbank.com.au"


def fake_cdr(detail_rate: str | None = None):
    listing = load("cba_mortgage_list.json")
    variable = load("cba_variable_home_loan.json")
    if detail_rate:
        variable["data"]["lendingRates"][0]["rate"] = detail_rate
    # List just the variable home loan, so the test controls every rate.
    listing["data"]["products"] = [
        {**listing["data"]["products"][0], "productId": variable["data"]["productId"]},
    ]
    listing["meta"] = {"totalRecords": 1, "totalPages": 1}

    def handler(req: httpx.Request) -> httpx.Response:
        if req.url.host == "register.example":
            return httpx.Response(200, json=load("register_brands.json"))
        if req.url.host != CBA:
            return httpx.Response(503)  # every other bank is down: must not break CommBank
        if req.url.path.endswith("/banking/products"):
            return httpx.Response(200, headers={"x-v": "5"}, json=listing)
        if req.headers.get("x-v") != "7":
            return httpx.Response(406, headers={"x-v": "7"}, json=load("cba_unsupported_version.json"))
        return httpx.Response(200, headers={"x-v": "7"}, json=variable)

    return httpx.AsyncClient(transport=httpx.MockTransport(handler))


async def ingest(engine, **kw):
    settings = Settings(register_url=REGISTER, concurrency_per_brand=2, retry_backoff_seconds=0)
    return await run(engine, settings, ["CommBank", "Westpac"], ("RESIDENTIAL_MORTGAGES",), http=fake_cdr(**kw))


async def test_ingest_negotiates_versions_and_isolates_failing_banks(engine):
    reports = {r.brand: r for r in await ingest(engine)}

    cba = reports["CommBank"]
    assert cba.error is None
    assert cba.products == 1 and cba.new == 6
    assert cba.versions == {"products:list": 5, "products:detail": 7}
    assert reports["Westpac"].error  # failed, recorded, did not stop CommBank


async def test_second_ingest_records_a_rate_change_and_the_api_reports_it(engine):
    await ingest(engine)
    second = {r.brand: r for r in await ingest(engine, detail_rate="0.0634")}
    assert second["CommBank"].changed == 1

    app.dependency_overrides[get_engine] = lambda: engine
    try:
        client = TestClient(app)
        assert client.get("/health").json() == {"status": "ok"}

        rates = client.get("/rates", params={"loan_purpose": "OWNER_OCCUPIED"}).json()
        assert rates[0]["rate_percent"] == 6.34  # the cut rate is now the cheapest, listed first
        assert [r["rate_percent"] for r in rates] == sorted(r["rate_percent"] for r in rates)

        # A borrower at 80% LVR only sees the band that contains 80%.
        at_80 = client.get("/rates", params={"loan_purpose": "OWNER_OCCUPIED", "lvr": 0.8}).json()
        assert at_80 and all(r["tier"] == "LVR 70.01% to 80%" for r in at_80)

        changes = client.get("/changes").json()
        assert len(changes) == 1
        assert changes[0]["change_bps"] == -25
        assert changes[0]["brand"] == "CommBank"

        history = client.get(f"/rates/{changes[0]['key']}/history").json()
        assert history["current_rate_percent"] == 6.34
        assert len(history["changes"]) == 1
        assert client.get("/rates/nope/history").status_code == 404
    finally:
        app.dependency_overrides.clear()

    with engine.connect() as conn:
        assert conn.execute(select(db.brands.c.last_error).where(db.brands.c.name == "Westpac")).scalar_one()


def test_lvr_band_edges_match_one_band(engine):
    # Westpac-style adjacent bands: "LVR up to 70%", "LVR 70% up to 80%", "LVR above 80%".
    from datetime import UTC, datetime

    from bank_rate_radar.normalise import normalise_product

    bands = [
        ("LVR up to 70%", "0", "0.70", "0.0600"),
        ("LVR 70% up to 80%", "0.70", "0.80", "0.0620"),
        ("LVR above 80%", "0.80", "0.95", "0.0650"),
    ]
    product = {
        "productId": "wbc-1",
        "name": "Flexi First",
        "productCategory": "RESIDENTIAL_MORTGAGES",
        "lendingRates": [
            {
                "lendingRateType": "VARIABLE",
                "rate": rate,
                "loanPurpose": "OWNER_OCCUPIED",
                "tiers": [{"name": name, "unitOfMeasure": "PERCENT", "minimumValue": lo, "maximumValue": hi}],
            }
            for name, lo, hi, rate in bands
        ],
    }
    records, _ = normalise_product("cba", product)
    with engine.begin() as conn:
        db.store_rates(conn, "cba", "RESIDENTIAL_MORTGAGES", records, datetime.now(UTC))

    app.dependency_overrides[get_engine] = lambda: engine
    try:
        client = TestClient(app)

        def at(lvr):
            return [r["rate_percent"] for r in client.get("/rates", params={"lvr": lvr}).json()]

        assert at(0.5) == [6.0]
        assert at(0.7) == [6.0]
        assert at(0.8) == [6.2]
        assert at(0.85) == [6.5]
        assert at(0.96) == []  # above every band
    finally:
        app.dependency_overrides.clear()


def test_savings_ranking_ignores_overdraft_rates_and_shows_conditions(engine):
    from datetime import UTC, datetime

    from bank_rate_radar.normalise import normalise_product

    account = {
        "productId": "txn-1",
        "name": "Everyday Account",
        "productCategory": "TRANS_AND_SAVINGS_ACCOUNTS",
        "eligibility": [{"eligibilityType": "MIN_AGE", "additionalValue": "18"}],
        # CommBank-style: an overdraft (lending) rate on a transaction account.
        "lendingRates": [{"lendingRateType": "VARIABLE", "rate": "0.1793"}],
        "depositRates": [{"depositRateType": "VARIABLE", "rate": "0.0010"}],
    }
    records, _ = normalise_product("cba", account)
    with engine.begin() as conn:
        db.store_rates(conn, "cba", "TRANS_AND_SAVINGS_ACCOUNTS", records, datetime.now(UTC))

    app.dependency_overrides[get_engine] = lambda: engine
    try:
        rates = TestClient(app).get("/rates", params={"category": "TRANS_AND_SAVINGS_ACCOUNTS"}).json()
    finally:
        app.dependency_overrides.clear()
    assert [r["rate_percent"] for r in rates] == [0.1]
    assert rates[0]["conditions"] == ["Min age: 18"]


def test_restricted_offers_are_distinct_from_incidental_mentions():
    from bank_rate_radar.api import is_restricted

    for name in ("Staff Housing Loan", "Essential Worker Home Loan - Owner Occupier", "DHOAS Premier Low Rate"):
        assert is_restricted(name, []), name
    for condition in (
        "Only available to AMP shareholders and AMP employees who apply directly through AMP Bank",
        "Other: Product available only for members who meet a recognised ADF milestone.",
        "You must have an existing home loan with us.",
        "Available to essential workers only",
        "Other: Restricted to eligible Australian Defence Force members",
        "Other: Applicant must be eligible as per Department of Veterans' Affairs...",
        "Available only to eligible winners of the Interesting Rates Competition",
        "You must have or be approved for a Westpac home or investment loan with a minimum loan size of $150k",
    ):
        assert is_restricted("Standard", [condition]), condition
    for condition in (
        "Staff",  # SWSbank lists it beside Business, Natural person and Student on ordinary term deposits
        "If applying through staff assisted channels",
        "You must be a member. Membership is open to current or retired employees of the Australian education "
        "sector or family members",
        "Available for Parent Equity, Bridging, Land Rent Scheme (ACT only), Construction, or Defence Home "
        "Ownership Assistance Scheme (DHOAS) loans",
        "New accounts do not include funds previously invested with Defence Bank.",
        "You must have a home loan with another lender to refinance.",
        "Min age: 18",
        "New customers",
    ):
        assert not is_restricted("Defence Bank", [condition]), condition


def test_savings_filter_and_group_before_limit(engine):
    from datetime import UTC, datetime

    from bank_rate_radar.normalise import normalise_product

    category = "TRANS_AND_SAVINGS_ACCOUNTS"
    with engine.begin() as conn:
        for brand, values in (("cba", [".115", ".081", ".08", ".08"]), ("ing", [".05"])):
            records = []
            for i, value in enumerate(values):
                rate = {"depositRateType": "FIXED", "rate": value}
                if i == 0 and brand == "cba":
                    condition = {
                        "rateApplicabilityType": "OTHER",
                        "additionalInfo": "Available only to eligible winners of the Interesting Rates Competition",
                    }
                    rate["tiers"] = [{"applicabilityConditions": [condition]}]
                rows, _ = normalise_product(
                    brand,
                    {"productId": str(i), "name": "Easy Saver", "productCategory": category, "depositRates": [rate]},
                )
                records.extend(rows)
            db.store_rates(conn, brand, category, records, datetime.now(UTC))
    app.dependency_overrides[get_engine] = lambda: engine
    try:
        client = TestClient(app)
        params = {"category": category}
        all_rows = client.get("/rates", params=params).json()
        assert [r["rate_percent"] for r in all_rows] == [11.5, 8.1, 8, 8, 5]
        assert all_rows[0]["restricted"] and all_rows[0]["more_rates"] == 3
        assert [r["unusual"] for r in all_rows] == [True, True, False, False, False]
        params.update(include_restricted=False, one_per_product=True, limit=2)
        rows = client.get("/rates", params=params).json()
        assert [(r["rate_percent"], r["more_rates"]) for r in rows] == [(8.1, 2), (5, 0)]
        rows = client.get("/rates", params={**params, "order": "asc"}).json()
        assert rows[1]["key"] == min(r["key"] for r in all_rows if r["rate_percent"] == 8)
    finally:
        app.dependency_overrides.pop(get_engine)


def test_product_name_lvr_bands():
    from decimal import Decimal

    from bank_rate_radar.api import name_lvr_band

    for name, low, high in [
        ("OMG Home Loan (P&I) LVR<60", None, "0.6"),
        ("Offset Home Loan LVR >60-80", "0.6", "0.8"),
        ("Basic Inv Loan (P&I) LVR>70", "0.7", None),
        ("CLASSIC HOME LOAN FIXED 1YR <60 LVR IO", None, "0.6"),
        ("CLASSIC HOME LOAN VARIABLE 60-80 LVR IO", "0.6", "0.8"),
        ("3YR >80-90 LVR IO", "0.8", "0.9"),
        ("CLASSIC HOME LOAN VARIABLE >90 LVR PI", "0.9", None),
        ("Choice Loan - LVR 60-70%", "0.6", "0.7"),
        ("Choice Loan - LVR < 60%", None, "0.6"),
        ("INVESTMENT LVR 80% (Interest Only)", None, "0.8"),
        ("I/O (60%-80% LVR)", "0.6", "0.8"),
        ("(80.01-90.00% LVR)", "0.8001", "0.9"),
        ("(60.01 -80.00% LVR)", "0.6001", "0.8"),
        ("P+I (up to 60%LVR)", None, "0.6"),
        ("Occ I/O (<80% LVR)", None, "0.8"),
        ("Momentum Home Loan 60LVR - Owner Occupied", None, "0.6"),
        ("Home Loan 2 year 60-80lvr - Owner Occupied", "0.6", "0.8"),
    ]:
        assert name_lvr_band(name) == (Decimal(low) if low else None, Decimal(high) if high else None), name
    for name in [
        "Australian Government 5% Deposit Scheme",
        "Low deposit home loan",
        "FIXED 3YR",
        "Home Loan 2.5% cashback",
        "PLUS HOME LOAN VARIABLE >90 PI",
        "LVR 1YR",
        "LVR 2 year",
        "LVR unknown",
    ]:
        assert name_lvr_band(name) is None, name


def test_name_lvr_filter_precedes_count_and_limit_and_defers_to_tier(engine):
    from datetime import UTC, datetime

    from bank_rate_radar.normalise import normalise_product

    category = "RESIDENTIAL_MORTGAGES"
    records, _ = normalise_product(
        "cba",
        {
            "productId": "1",
            "name": "Momentum 60-80LVR",
            "productCategory": category,
            "lendingRates": [
                {"lendingRateType": "VARIABLE", "rate": ".05"},
                {
                    "lendingRateType": "VARIABLE",
                    "rate": ".06",
                    "tiers": [{"name": "LVR", "unitOfMeasure": "PERCENT", "minimumValue": ".8", "maximumValue": ".9"}],
                },
            ],
        },
    )
    with engine.begin() as conn:
        db.store_rates(conn, "cba", category, records, datetime.now(UTC))
    app.dependency_overrides[get_engine] = lambda: engine
    try:
        client = TestClient(app)

        def ranked(**params):
            rows = client.get("/rates", params={"limit": 1, **params}).json()
            return [(r["rate_percent"], r["more_rates"]) for r in rows]

        assert ranked() == [(5, 1)]
        assert ranked(lvr=0.6) == []
        assert ranked(lvr=0.8) == [(5, 0)]
        assert ranked(lvr=0.85) == [(6, 0)]
    finally:
        app.dependency_overrides.pop(get_engine)


def test_deposit_restrictions_only_use_product_names():
    from bank_rate_radar.api import is_restricted

    for name in [
        "AMP Bank GO 12 Month Business Term Deposit",
        "Business 10 Mth Special Offer",
        "3 MTH FIXED TERM BUS",
        "Business+ Saver",
        "SMSF Term Deposits",
        "Online Term Deposit (SMSF)",
        "Online Term Deposit (Trust)",
        "SELFMANAGED SUPER FUND",
        "SELF-MANAGED SUPER FUND",
        "Self-Managed Superfund Account",
        "DIY Super Saver",
        "Farm Management Deposit 12M (Interest at Maturity)",
        "FARM MANAGEMENT DEP",
        "Farm Management Account",
        "INV - 12 Mth FMD Trf 6 Mthly",
        "FIRSTBIZ ONLINE SAVER",
        "Superannuation Savings Account",
        "STAR SAVER CONTROLLED MONEY ACCOUNT (SOLICITORS ONLY)",
        "Commercial Saver",
        "School 30-90 Day Flexible Term Deposit",
        "Preschool Savings Account",
    ]:
        assert is_restricted(name, [], kind="deposit"), name
        assert not is_restricted(name, [], kind="lending"), name
    for name in [
        "Super Saver",
        "Scoot Super Saver",
        "U30 SUPER CHARGE Account",
        "Super Youth Saver",
        "Kids Club Savings",
        "Christmas Club Account",
        "Fixed Term Deposit - Personal",
        "Term Deposit 12 months",
        "INV - 12 Mth Capitalise",
    ]:
        assert not is_restricted(name, ["Personal, Business, Trust, SMSF"], kind="deposit"), name


def test_business_deposit_is_tagged_and_filtered_before_limit(engine):
    from datetime import UTC, datetime

    from bank_rate_radar.normalise import normalise_product

    category = "TERM_DEPOSITS"
    records = []
    for name, rate in [("Business Term Deposit", ".06"), ("INV - 12 Mth Capitalise", ".05")]:
        rows, _ = normalise_product(
            "cba",
            {
                "productId": name,
                "name": name,
                "productCategory": category,
                "eligibility": [{"eligibilityType": "BUSINESS"}, {"eligibilityType": "INDIVIDUAL"}],
                "depositRates": [{"depositRateType": "FIXED", "rate": rate}],
            },
        )
        records.extend(rows)
    with engine.begin() as conn:
        db.store_rates(conn, "cba", category, records, datetime.now(UTC))

    app.dependency_overrides[get_engine] = lambda: engine
    try:
        client = TestClient(app)
        params = {"category": category, "limit": 1}
        assert client.get("/rates", params=params).json()[0]["restricted"]
        rows = client.get("/rates", params={**params, "include_restricted": False}).json()
        assert [(r["rate_percent"], r["restricted"]) for r in rows] == [(5, False)]
    finally:
        app.dependency_overrides.pop(get_engine)

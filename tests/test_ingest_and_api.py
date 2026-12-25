"""End to end: a fake CDR (serving real saved responses) -> ingest -> API."""

import asyncio

import httpx
import pytest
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


@pytest.mark.parametrize("whole_percent", [False, True])
def test_lvr_band_edges_match_one_band(engine, whole_percent):
    # Westpac-style adjacent bands: "LVR up to 70%", "LVR 70% up to 80%", "LVR above 80%".
    from datetime import UTC, datetime

    from bank_rate_radar.normalise import normalise_product

    bands = [
        ("LVR up to 70%", "0", "0.70", "0.0600"),
        ("LVR 70% up to 80%", "0.70", "0.80", "0.0620"),
        ("LVR above 80%", "0.80", "0.95", "0.0650"),
    ]
    if whole_percent:
        bands = [
            ("1 year fixed", "1", "70", ".06"),
            ("LVR", "70", "80", ".062"),
            ("OO PI V 80-95", "80", "95", ".065"),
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

        if whole_percent:
            assert at(0.01) == []
            assert client.get("/rates").json()[0]["tier"] == "1 year fixed 1% to 70%"
        assert at(0.5) == [6.0]
        assert at(0.7) == [6.0]
        assert at(0.8) == [6.2]
        offer = client.get("/rates", params={"lvr": 0.8}).json()[0]
        assert offer["lvr_rule"] == "LVR above 70% and up to 80% · bank tier"
        assert offer["last_seen_at"].endswith("Z")
        assert offer["last_seen_status"] in {"current", "stale", "unknown"}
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

    for name in (
        "Team Member Home Loan",
        "Staff Housing Loan",
        "Essential Worker Home Loan - Owner Occupier",
        "DHOAS Premier Low Rate",
    ):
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


@pytest.mark.parametrize(
    "tier, fallback", [("LVR", []), ("OO PI V 80-90", [{"name": "LVR", "unitOfMeasure": "PERCENT"}])]
)
def test_name_lvr_filter_precedes_count_and_limit_and_defers_to_tier(engine, tier, fallback):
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
                {"lendingRateType": "VARIABLE", "rate": ".05", "tiers": fallback},
                {
                    "lendingRateType": "VARIABLE",
                    "rate": ".06",
                    "tiers": [{"name": tier, "unitOfMeasure": "PERCENT", "minimumValue": ".8", "maximumValue": ".9"}],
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


def test_business_deposit_restrictions_only_use_product_names():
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


def test_club_deposits_need_evidence_of_organisation_only_access():
    from bank_rate_radar.api import is_restricted

    for name, condition in [
        ("EVERYDAY CLUB ACCOUNT", "Other: Club, Not for Profit, Community Group"),
        ("WAW Club Community Saver", "Other: Club or Community Organisations"),
        ("Community Solutions Cash Reserve", "Business: Not-for-profit organisations including charities"),
        ("Society Cheque Account", "Other: Not-for-profit organisations including charities"),
        ("Club Account", "Other: Individual Incorporated and Unincorporated Clubs and Organisations"),
        ("Community Account", "Business"),
        ("Our Community", "Other: Eligible Community organisations only"),
    ]:
        assert is_restricted(name, [condition], kind="deposit"), name
        assert not is_restricted(name, [condition]), name
    for name, conditions in [
        ("Christmas Club", []),
        ("Christmas Club", ["Business"]),
        ("Christmas Club", ["Business", "Natural person", "Other: Associations and club accounts eligible"]),
        ("Kids Club Savings", ["Max age: 11", "Business"]),
        ("Community Reward Account", ["Business", "Natural person: Australian resident"]),
        ("Community Saver", ["Other: Members only"]),
        ("Everyday Saver", ["Business"]),
    ]:
        assert not is_restricted(name, conditions, kind="deposit"), name


def test_special_loan_tiers_are_filtered_before_grouping_and_limit(engine):
    from datetime import UTC, datetime

    from bank_rate_radar.normalise import normalise_product

    category = "RESIDENTIAL_MORTGAGES"
    records, _ = normalise_product(
        "cba",
        {
            "productId": "1",
            "name": "Flexi First Option Home Loan - Veterans",
            "productCategory": category,
            "lendingRates": [
                {
                    "lendingRateType": "VARIABLE",
                    "rate": rate,
                    "additionalInfo": "Green Plus Home Loan",
                    "tiers": [{"name": name, "unitOfMeasure": "PERCENT"}],
                }
                for name, rate in [
                    ("Home Guarantee Scheme", ".04"),
                    ("40 Year Construction Package", ".05"),
                    ("LVR", ".06"),
                ]
            ],
        },
    )
    with engine.begin() as conn:
        db.store_rates(conn, "cba", category, records, datetime.now(UTC))
    app.dependency_overrides[get_engine] = lambda: engine
    try:
        client = TestClient(app)
        rows = client.get("/rates").json()
        assert rows[0]["restricted"]
        assert [r["purpose_note"] for r in rows] == ["First home buyers / government scheme", "Building or land", None]
        params = {"include_special": False, "one_per_product": True, "limit": 1}
        assert [(r["rate_percent"], r["more_rates"]) for r in client.get("/rates", params=params).json()] == [(6, 0)]
    finally:
        app.dependency_overrides.pop(get_engine)


def test_special_home_loan_names():
    from bank_rate_radar.api import purpose_note

    for label, names in {
        "First home buyers / government scheme": [
            "First Home Loan",
            "liteBlue FHB Non Scheme O/Occ P+I (up to 95%LVR)",
            "Home Buyers Scheme Home Loan",
            "First Home Buyers (Bendigo Complete Home Loan)",
            "Government Scheme HL",
            "Australian Government 5% Deposit Scheme",
            "liteBlue Deposit Scheme O/Occ P+I",
        ],
        "Energy-efficient homes": [
            "ECO Home Loan",
            "Inv Green Plus Home Loan IO",
            "Clean Energy Home Loan",
            "Sustainable Upgrades Home Loan",
        ],
        "Building or land": ["Construction Loan", "Basic Variable OO Construction", "Land Loan Var Rate I/O"],
        "Bridging": ["CLASSIC HOME LOAN BRIDGING VARIABLE", "Relocation Loan with end"],
        "Reverse mortgage": ["REVERSE MORTGAGE LOAN"],
        None: [
            "Flexi First: Our lowest online variable home loan rate",
            "First Option Home Loan",
            "Low deposit home loan",
            "Home Loan-Package",
        ],
    }.items():
        for name in names:
            assert purpose_note(name, None) == label, name


@pytest.mark.parametrize(("category", "kind"), [("RESIDENTIAL_MORTGAGES", "lending"), ("TERM_DEPOSITS", "deposit")])
def test_term_filter_matches_equivalent_periods_and_preserves_bank_terms(engine, category, kind):
    from datetime import UTC, datetime

    from bank_rate_radar.normalise import normalise_product

    groups = [("P1Y", "P12M", "P365D"), ("P3Y", "P36M"), ("P7Y", "P84M"), ("P730D",), ("P2Y", "P24M"), ("P6M",)]
    product = {
        "productId": "fixed",
        "name": "Fixed",
        "productCategory": category,
        f"{kind}Rates": [
            {f"{kind}RateType": "FIXED", "rate": "0.05", "additionalValue": term} for group in groups for term in group
        ],
    }
    records, _ = normalise_product("cba", product)
    with engine.begin() as conn:
        db.store_rates(conn, "cba", category, records, datetime.now(UTC))
    app.dependency_overrides[get_engine] = lambda: engine
    try:
        client = TestClient(app)
        for group in groups:
            for term in group:
                rows = client.get("/rates", params={"category": category, "term": term}).json()
                assert sorted(row["term"] for row in rows) == sorted(group), term
        for term in ("P3Yx", "p3y", "P3Y1M", "P03Y"):
            assert client.get("/rates", params={"category": category, "term": term}).json() == []
    finally:
        app.dependency_overrides.pop(get_engine)


def test_trends_close_on_brisbane_sunday_and_month_end(engine):
    from datetime import UTC, datetime

    from bank_rate_radar.normalise import normalise_product

    category = "RESIDENTIAL_MORTGAGES"
    with engine.begin() as conn:
        # 31 Jan 2027 is Sunday. Brisbane crosses both boundaries at 14:00 UTC.
        for at, value in [
            ("2027-01-22T01:00", "0.060"),
            ("2027-01-31T13:59", "0.062"),
            ("2027-01-31T14:00", "0.065"),
            ("2027-02-01T03:00", "0.061"),
            ("2027-02-10T02:00", "0.061"),
        ]:
            records, _ = normalise_product(
                "cba",
                {
                    "productId": "loan",
                    "name": "Loan",
                    "productCategory": category,
                    "lendingRates": [{"lendingRateType": "VARIABLE", "rate": value}],
                },
            )
            db.store_rates(conn, "cba", category, records, datetime.fromisoformat(at).replace(tzinfo=UTC))

    app.dependency_overrides[get_engine] = lambda: engine
    try:
        client = TestClient(app)
        offers = client.get(f"/trend-products?brand_id=cba&category={category}").json()
        assert len(offers) == 1
        assert client.get(f"/trend-products?brand_id=ing&category={category}").json() == []
        url = f"/rates/{offers[0]['key']}/history"
        weekly = client.get(url, params={"interval": "week"}).json()["points"]
        assert [p["rate_percent"] for p in weekly] == [6, 6.2, 6.1, 6.1]
        assert client.get(url, params={"interval": "month"}).json()["points"] == [
            {"date": "2027-01-31", "rate_percent": 6.2},
            {"date": "2027-02-10", "rate_percent": 6.1},
        ]
    finally:
        app.dependency_overrides.clear()


def _home_loan(name, rate, *, tier=None):
    lending = {
        "lendingRateType": "VARIABLE",
        "rate": rate,
        "loanPurpose": "OWNER_OCCUPIED",
        "repaymentType": "PRINCIPAL_AND_INTEREST",
    }
    if tier:
        lending["tiers"] = [tier]
    return {
        "productId": name,
        "name": name,
        "productCategory": "RESIDENTIAL_MORTGAGES",
        "lendingRates": [lending],
    }


def test_known_lvr_bands_rank_ahead_of_unknown_limits_before_grouping(engine):
    from datetime import UTC, datetime

    from bank_rate_radar.normalise import normalise_product

    category = "RESIDENTIAL_MORTGAGES"
    band_80 = {"name": "LVR", "unitOfMeasure": "PERCENT", "minimumValue": "0.70", "maximumValue": "0.80"}
    band_60 = {"name": "LVR", "unitOfMeasure": "PERCENT", "minimumValue": "0", "maximumValue": "0.60"}
    offers = [
        ("cba", "Unknown Cheap", ".05", None),
        ("cba", "Known Match Slow", ".062", band_80),
        ("ing", "Known Match Fast", ".058", band_80),
        ("ing", "Unknown Mid", ".055", None),
        ("cba", "Outside Band", ".04", band_60),
    ]
    by_brand = {"cba": [], "ing": []}
    for brand, name, rate, tier in offers:
        records, _ = normalise_product(brand, _home_loan(name, rate, tier=tier))
        by_brand[brand].extend(records)
    with engine.begin() as conn:
        for brand, records in by_brand.items():
            db.store_rates(conn, brand, category, records, datetime.now(UTC))
    app.dependency_overrides[get_engine] = lambda: engine
    try:
        client = TestClient(app)
        unfiltered = [r["product"] for r in client.get("/rates", params={"limit": 10}).json()]
        assert unfiltered[0] == "Outside Band"
        rows = client.get("/rates", params={"lvr": 0.8, "limit": 10}).json()
        assert [r["product"] for r in rows] == [
            "Known Match Fast",
            "Known Match Slow",
            "Unknown Cheap",
            "Unknown Mid",
        ]
        assert [r["rate_percent"] for r in rows[:2]] == [5.8, 6.2]
        assert [r["rate_percent"] for r in rows[2:]] == [5.0, 5.5]
        grouped = client.get("/rates", params={"lvr": 0.8, "one_per_product": True, "limit": 2}).json()
        assert [r["product"] for r in grouped] == ["Known Match Fast", "Known Match Slow"]
        saver, _ = normalise_product(
            "cba",
            {
                "productId": "save",
                "name": "Saver",
                "productCategory": "TRANS_AND_SAVINGS_ACCOUNTS",
                "depositRates": [{"depositRateType": "VARIABLE", "rate": "0.04"}],
            },
        )
        with engine.begin() as conn:
            db.store_rates(conn, "cba", "TRANS_AND_SAVINGS_ACCOUNTS", saver, datetime.now(UTC))
        savings = client.get("/rates", params={"category": "TRANS_AND_SAVINGS_ACCOUNTS"}).json()
        assert [r["rate_percent"] for r in savings] == [4.0]
    finally:
        app.dependency_overrides.pop(get_engine)


def test_last_seen_is_stale_only_after_brisbane_0600_refresh(engine, monkeypatch):
    from datetime import UTC, datetime, timedelta

    from bank_rate_radar.api import last_seen_status
    from bank_rate_radar.normalise import normalise_product

    # 25 Dec 2026 20:00 UTC is 26 Dec 06:00 Brisbane.
    seen = datetime(2026, 12, 24, 20, 5, tzinfo=UTC)  # 25 Dec 06:05 Brisbane
    before = datetime(2026, 12, 25, 19, 30, tzinfo=UTC)  # 26 Dec 05:30 Brisbane
    after = datetime(2026, 12, 25, 20, 5, tzinfo=UTC)  # 26 Dec 06:05 Brisbane
    assert last_seen_status(seen, before) == "current"
    assert last_seen_status(seen, after) == "stale"
    assert last_seen_status(None, after) == "unknown"
    assert last_seen_status(after - timedelta(minutes=1), after) == "current"

    records, _ = normalise_product("cba", _home_loan("Fresh Loan", ".06"))
    with engine.begin() as conn:
        db.store_rates(conn, "cba", "RESIDENTIAL_MORTGAGES", records, seen)

    class Frozen(datetime):
        @classmethod
        def now(cls, tz=None):
            value = before
            return value if tz is None else value.astimezone(tz)

    monkeypatch.setattr("bank_rate_radar.api.datetime", Frozen)
    app.dependency_overrides[get_engine] = lambda: engine
    try:
        client = TestClient(app)
        assert client.get("/rates").json()[0]["last_seen_status"] == "current"
        Frozen.now = classmethod(lambda cls, tz=None: after if tz is None else after.astimezone(tz))
        assert client.get("/rates").json()[0]["last_seen_status"] == "stale"
    finally:
        app.dependency_overrides.pop(get_engine)


async def test_missing_product_is_not_retried_and_does_not_withdraw_rates(engine):
    listing = load("cba_mortgage_list.json")
    variable = load("cba_variable_home_loan.json")
    listing["data"]["products"] = [
        {**listing["data"]["products"][0], "productId": variable["data"]["productId"]},
        {**listing["data"]["products"][0], "productId": "gone"},
    ]
    listing["meta"] = {"totalRecords": 2, "totalPages": 1}
    hits = {"gone": 0}

    def handler(req: httpx.Request) -> httpx.Response:
        if req.url.host == "register.example":
            return httpx.Response(200, json=load("register_brands.json"))
        if req.url.host != CBA:
            return httpx.Response(503)
        if req.url.path.endswith("/banking/products"):
            return httpx.Response(200, headers={"x-v": "5"}, json=listing)
        if req.url.path.endswith("/gone"):
            hits["gone"] += 1
            return httpx.Response(404)
        if req.headers.get("x-v") != "7":
            return httpx.Response(406, headers={"x-v": "7"}, json=load("cba_unsupported_version.json"))
        return httpx.Response(200, headers={"x-v": "7"}, json=variable)

    settings = Settings(register_url=REGISTER, concurrency_per_brand=2, retry_backoff_seconds=0)
    http = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    first = {r.brand: r for r in await run(engine, settings, ["CommBank"], ("RESIDENTIAL_MORTGAGES",), http=http)}
    assert first["CommBank"].error is None
    assert first["CommBank"].product_errors == 1
    assert first["CommBank"].new == 6
    assert first["CommBank"].withdrawn == 0
    assert hits["gone"] == 1

    with engine.connect() as conn:
        active = conn.execute(select(db.rates.c.active)).all()
    assert active and all(row.active for row in active)


async def test_502_and_connect_errors_recover_without_stopping_other_banks(engine):
    listing = load("cba_mortgage_list.json")
    variable = load("cba_variable_home_loan.json")
    listing["data"]["products"] = [
        {**listing["data"]["products"][0], "productId": variable["data"]["productId"]},
    ]
    listing["meta"] = {"totalRecords": 1, "totalPages": 1}
    attempts = {"list": 0}

    def handler(req: httpx.Request) -> httpx.Response:
        if req.url.host == "register.example":
            return httpx.Response(200, json=load("register_brands.json"))
        if req.url.host != CBA:
            raise httpx.ConnectError("down", request=req)
        if req.url.path.endswith("/banking/products"):
            attempts["list"] += 1
            if attempts["list"] == 1:
                return httpx.Response(502)
            return httpx.Response(200, headers={"x-v": "5"}, json=listing)
        if req.headers.get("x-v") != "7":
            return httpx.Response(406, headers={"x-v": "7"}, json=load("cba_unsupported_version.json"))
        return httpx.Response(200, headers={"x-v": "7"}, json=variable)

    settings = Settings(register_url=REGISTER, concurrency_per_brand=2, retry_backoff_seconds=0)
    http = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    reports = {
        r.brand: r for r in await run(engine, settings, ["CommBank", "Westpac"], ("RESIDENTIAL_MORTGAGES",), http=http)
    }
    assert reports["CommBank"].error is None
    assert reports["CommBank"].new == 6
    assert attempts["list"] == 2
    assert reports["Westpac"].error


async def test_ingest_bounds_simultaneous_banks_and_keeps_register_order(engine):
    brands = [
        {
            "dataHolderBrandId": f"brand-{i}",
            "brandName": f"Bank {i}",
            "publicBaseUri": f"https://bank{i}.example",
        }
        for i in range(6)
    ]
    registry = {"data": brands, "links": {}, "meta": {"totalRecords": 6, "totalPages": 1}}
    active: dict[str, int] = {}
    peak = 0
    lock = asyncio.Lock()

    async def handler(req: httpx.Request) -> httpx.Response:
        nonlocal peak
        if req.url.host == "register.example":
            return httpx.Response(200, json=registry)
        host = req.url.host or ""
        async with lock:
            active[host] = active.get(host, 0) + 1
            peak = max(peak, len(active))
        try:
            await asyncio.sleep(0.03)
            if host == "bank0.example":
                raise httpx.ConnectError("down", request=req)
            return httpx.Response(
                200,
                headers={"x-v": "5"},
                json={"data": {"products": []}, "links": {}, "meta": {"totalRecords": 0, "totalPages": 1}},
            )
        finally:
            async with lock:
                active[host] -= 1
                if active[host] == 0:
                    del active[host]

    settings = Settings(
        register_url=REGISTER,
        concurrency_per_brand=2,
        brand_concurrency=2,
        retry_backoff_seconds=0,
    )
    http = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    reports = await asyncio.wait_for(
        run(engine, settings, None, ("RESIDENTIAL_MORTGAGES",), http=http),
        timeout=5,
    )
    assert [r.brand for r in reports] == [f"Bank {i}" for i in range(6)]
    assert peak == 2
    assert reports[0].error
    assert all(r.error is None for r in reports[1:])


def test_brand_concurrency_cannot_deadlock_the_daily_job():
    from pydantic import ValidationError

    with pytest.raises(ValidationError):
        Settings(brand_concurrency=0)

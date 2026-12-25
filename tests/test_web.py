"""The web page: served with a strict security policy, and safe with untrusted bank data."""

import json
import re
import shutil
import subprocess
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from bank_rate_radar.api import app

WEB = Path(__file__).parents[1] / "src" / "bank_rate_radar" / "web"


@pytest.mark.parametrize(
    ("path", "media"),
    [("/", "text/html"), ("/app.js", "text/javascript"), ("/app.css", "text/css"), ("/logo.svg", "image/svg+xml")],
)
def test_page_files_are_served_with_security_headers(path, media):
    res = TestClient(app).get(path)
    assert res.status_code == 200
    assert res.headers["content-type"].startswith(media)
    csp = res.headers["content-security-policy"]
    assert "script-src 'self'" in csp and "'unsafe-inline'" not in csp
    assert "frame-ancestors 'none'" in csp
    assert res.headers["x-content-type-options"] == "nosniff"


def test_page_has_no_inline_script_or_style():
    """Inline code would be blocked by the policy above, so none may exist."""
    html = (WEB / "index.html").read_text()
    assert not re.search(r"<script(?![^>]*\bsrc=)[^>]*>", html)
    assert "<style" not in html and " style=" not in html
    assert not re.search(r"\son[a-z]+=", html)  # no onclick= etc.


def test_script_never_inserts_bank_data_as_html():
    """Product names and conditions come from 115 banks: text only, never markup."""
    js = (WEB / "app.js").read_text()
    for sink in ("innerHTML", "outerHTML", "insertAdjacentHTML", "document.write", "eval("):
        assert sink not in js, sink


def test_zero_percent_lending_rates_are_not_ranked(engine):
    """People First Bank publishes a 0% 'Fee Assistance Loan'; it topped the home-loan list."""
    from datetime import UTC, datetime

    from bank_rate_radar import db
    from bank_rate_radar.api import get_engine
    from bank_rate_radar.normalise import normalise_product

    product = {
        "productId": "p1",
        "name": "Loans",
        "productCategory": "RESIDENTIAL_MORTGAGES",
        "lendingRates": [
            {"lendingRateType": "VARIABLE", "rate": "0", "loanPurpose": "OWNER_OCCUPIED", "additionalInfo": "fee aid"},
            {"lendingRateType": "VARIABLE", "rate": "0.061", "loanPurpose": "OWNER_OCCUPIED"},
        ],
    }
    records, _ = normalise_product("cba", product)
    with engine.begin() as conn:
        db.store_rates(conn, "cba", "RESIDENTIAL_MORTGAGES", records, datetime.now(UTC))
    app.dependency_overrides[get_engine] = lambda: engine
    try:
        rates = TestClient(app).get("/rates", params={"loan_purpose": "OWNER_OCCUPIED"}).json()
    finally:
        app.dependency_overrides.pop(get_engine)
    assert [r["rate_percent"] for r in rates] == [6.1]


def test_zero_percent_deposit_rates_stay_listed_and_times_are_utc(engine):
    """0% is a real savings rate (an everyday account), unlike a 0% home loan.

    SQLite drops the time zone, so the API must mark times as UTC itself, or
    browsers read them as local time and show them 10 hours off in Brisbane.
    """
    from datetime import UTC, datetime

    from bank_rate_radar import db
    from bank_rate_radar.api import get_engine
    from bank_rate_radar.normalise import normalise_product

    product = {
        "productId": "s1",
        "name": "Everyday",
        "productCategory": "TRANS_AND_SAVINGS_ACCOUNTS",
        "depositRates": [{"depositRateType": "VARIABLE", "rate": "0"}],
    }
    records, _ = normalise_product("cba", product)
    with engine.begin() as conn:
        db.store_rates(conn, "cba", "TRANS_AND_SAVINGS_ACCOUNTS", records, datetime.now(UTC))
    app.dependency_overrides[get_engine] = lambda: engine
    try:
        rates = TestClient(app).get("/rates", params={"category": "TRANS_AND_SAVINGS_ACCOUNTS"}).json()
    finally:
        app.dependency_overrides.pop(get_engine)
    assert [r["rate_percent"] for r in rates] == [0.0]
    assert datetime.fromisoformat(rates[0]["last_changed_at"]).utcoffset() is not None


def test_changes_include_comparison_rates_for_comparison_only_moves(engine):
    """A change of 0 bps means only the comparison rate moved; the page needs both values to say so."""
    from datetime import UTC, datetime, timedelta

    from bank_rate_radar import db
    from bank_rate_radar.api import get_engine
    from bank_rate_radar.normalise import normalise_product

    def product(comparison: str) -> dict:
        return {
            "productId": "p1",
            "name": "Basic Home Loan",
            "productCategory": "RESIDENTIAL_MORTGAGES",
            "lendingRates": [
                {
                    "lendingRateType": "VARIABLE",
                    "rate": "0.061",
                    "comparisonRate": comparison,
                    "loanPurpose": "OWNER_OCCUPIED",
                }
            ],
        }

    now = datetime.now(UTC)
    for at, comparison in ((now - timedelta(days=1), "0.0625"), (now, "0.0631")):
        records, _ = normalise_product("cba", product(comparison))
        with engine.begin() as conn:
            db.store_rates(conn, "cba", "RESIDENTIAL_MORTGAGES", records, at)
    app.dependency_overrides[get_engine] = lambda: engine
    try:
        changes = TestClient(app).get("/changes").json()
    finally:
        app.dependency_overrides.pop(get_engine)
    assert len(changes) == 1
    ch = changes[0]
    assert ch["change_bps"] == 0
    assert (ch["old_comparison_rate_percent"], ch["new_comparison_rate_percent"]) == (6.25, 6.31)


def test_rankings_have_opt_in_restrictions_and_plain_labels():
    html = (WEB / "index.html").read_text()
    js = (WEB / "app.js").read_text()
    assert html.count('type="checkbox" name="include_restricted"') == 3
    assert html.count("Show restricted and special-purpose loans") == 1
    assert html.count("Show business and restricted accounts") == 2
    assert "values.include_special = form.elements.include_restricted.checked" in js
    assert "rate.purpose_note" in js
    assert "80% (20% deposit)" in html and "comparison rate includes most fees" in html
    assert "one_per_product: true" in js and "Unusually high: confirm with the bank" in js
    assert "percentage points" in js and " bps" not in js
    assert "LVR limit unknown · eligibility not confirmed" in js
    assert "inferred from name" in js
    assert "confirm eligibility with the bank" in js
    assert "confirm with the bank" in js
    assert "Last seen unknown" in js and "Stale · last seen" in js
    assert "Australia/Brisbane" in js
    assert "other rates for that product are grouped" in html
    assert "listed before offers whose LVR limit is unknown" in html
    assert "not approval" in html
    assert "06:00 Brisbane" in html
    assert "Math.max(0, diff)" not in js
    assert "vsFirstYear(diff)" in js


@pytest.mark.skipif(not shutil.which("node"), reason="Node required for the JavaScript display check")
def test_year_one_interest_delta_keeps_its_sign_and_zero_is_neutral():
    js = (WEB / "app.js").read_text()
    money = re.search(r"const money = value => value\.toLocaleString\(\"en-AU\", \{.*?\}\);", js, re.S)
    helper = re.search(r"function vsFirstYear\(diff\) \{.*?\n\}", js, re.S)
    assert money and helper
    script = (
        money.group(0)
        + "\n"
        + helper.group(0)
        + "\nconsole.log(JSON.stringify(["
        + "vsFirstYear(1201.4), vsFirstYear(-1201.4), vsFirstYear(0), vsFirstYear(0.4), vsFirstYear(-0.4)"
        + "]));\n"
    )
    shown = json.loads(subprocess.check_output(["node", "-e", script], text=True))
    assert shown == ["+$1,201 vs #1", "-$1,201 vs #1", "$0 vs #1", "$0 vs #1", "$0 vs #1"]

from decimal import Decimal

import pytest
from conftest import load

from bank_rate_radar.normalise import normalise_product, tier_kind


@pytest.mark.parametrize(
    ("name", "unit", "kind"),
    [
        # Real tier names from CommBank, Westpac, ING and Macquarie on 5 Dec 2026.
        ("LVR", "PERCENT", "LVR"),
        ("LVR up to 70%", "PERCENT", "LVR"),
        ("LVR above 70% to 80%", "PERCENT", "LVR"),
        ("Loan to Value Ratio", "PERCENT", "LVR"),
        ("Basic owner occupied principal and interest max LVR 80% fixed rate", "PERCENT", "LVR"),
        ("BALANCE", "DOLLAR", "BALANCE"),
        ("Total borrowing", "DOLLAR", "BALANCE"),
        ("Interest rate discount", "PERCENT", "OTHER"),
        (None, None, None),
    ],
)
def test_tier_kind_recognises_every_lvr_naming(name, unit, kind):
    assert tier_kind(name, unit) == kind


def test_variable_home_loan_has_one_record_per_lvr_band():
    product = load("cba_variable_home_loan.json")["data"]
    records, problems = normalise_product("cba", product)

    assert problems == []
    assert len(records) == len(product["lendingRates"])
    first = records[0]
    assert first.kind == "lending"
    assert first.rate_type == "VARIABLE"
    assert first.rate == Decimal("0.0659")
    assert first.comparison_rate == Decimal("0.0661")
    assert first.loan_purpose == "OWNER_OCCUPIED"
    assert first.repayment_type == "PRINCIPAL_AND_INTEREST"
    assert (first.tier_name, first.tier_min, first.tier_max) == ("LVR", Decimal("0"), Decimal("0.60"))
    assert first.term is None


def test_fixed_rate_keeps_its_term():
    records, _ = normalise_product("cba", load("cba_fixed_home_loan.json")["data"])
    fixed = [r for r in records if r.rate_type == "FIXED"]
    assert fixed and all(r.term == "P1Y" for r in fixed)


def test_deposit_bonus_text_is_not_mistaken_for_a_term():
    records, problems = normalise_product("ing", load("ing_savings_booster.json")["data"])
    assert problems == []
    by_type = {}
    for r in records:
        by_type.setdefault(r.rate_type, []).append(r)
    assert by_type["INTRODUCTORY"][0].term == "P1M"
    # BONUS additionalValue is a sentence about growing the balance, not a duration.
    assert all(r.term is None for r in by_type["BONUS"])
    assert all(r.kind == "deposit" for r in records)


def test_keys_are_unique_and_stable():
    product = load("ing_savings_booster.json")["data"]
    first, _ = normalise_product("ing", product)
    second, _ = normalise_product("ing", product)
    assert len({r.key for r in first}) == len(first)
    assert [r.key for r in first] == [r.key for r in second]


def test_bad_rate_values_are_skipped_and_reported():
    product = {
        "productId": "p1",
        "name": "Broken",
        "productCategory": "RESIDENTIAL_MORTGAGES",
        "lendingRates": [
            {"lendingRateType": "VARIABLE", "rate": "abc"},
            {"lendingRateType": "VARIABLE", "rate": "6.5"},  # a percent, not a fraction: out of range
            {"lendingRateType": "VARIABLE", "rate": "1"},  # 100%: a real bank sent this
            {"lendingRateType": "VARIABLE", "rate": "0.065"},
        ],
    }
    records, problems = normalise_product("x", product)
    assert [r.rate for r in records] == [Decimal("0.065")]
    assert len(problems) == 3


def test_deposit_rates_have_a_lower_ceiling_than_loans():
    product = {
        "productId": "s1",
        "name": "S24 Business Transaction Account",
        "productCategory": "TRANS_AND_SAVINGS_ACCOUNTS",
        "depositRates": [
            {"depositRateType": "VARIABLE", "rate": "0.25"},  # Traditional Credit Union, Dec 2026
            {"depositRateType": "VARIABLE", "rate": "0.045"},
        ],
        "lendingRates": [{"lendingRateType": "VARIABLE", "rate": "0.1793"}],  # a real overdraft rate
    }
    records, problems = normalise_product("x", product)
    assert sorted(r.rate for r in records) == [Decimal("0.045"), Decimal("0.1793")]
    assert len(problems) == 1


def test_conditions_sent_as_one_object_do_not_break_the_product():
    """Woolworths Team Bank sends applicabilityConditions as an object, not a list; it failed the whole bank."""

    def conditions(value):
        rate = {"lendingRateType": "VARIABLE", "rate": "0.06", "applicabilityConditions": value}
        product = {"productId": "p", "name": "Loan", "productCategory": "RESIDENTIAL_MORTGAGES", "lendingRates": [rate]}
        return normalise_product("wtb", product)[0][0].conditions

    assert conditions({"additionalInfoUri": "", "additionalInfo": ""}) == ()
    assert conditions({"rateApplicabilityType": "NEW_CUSTOMER", "additionalInfo": ""}) == ("New customer",)
    assert conditions(["unexpected text"]) == ()

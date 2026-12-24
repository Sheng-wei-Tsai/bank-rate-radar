from dataclasses import replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal

from conftest import load
from sqlalchemy import select

from bank_rate_radar import db
from bank_rate_radar.normalise import normalise_product

T0 = datetime(2026, 12, 1, tzinfo=UTC)
CAT = "RESIDENTIAL_MORTGAGES"


def records():
    recs, _ = normalise_product("cba", load("cba_variable_home_loan.json")["data"])
    return recs


def test_first_ingest_adds_rates_and_no_changes(engine):
    with engine.begin() as conn:
        res = db.store_rates(conn, "cba", CAT, records(), T0)
        assert res.new == len(records()) and res.changed == 0
        assert conn.execute(select(db.rate_changes)).all() == []


def test_same_data_again_is_unchanged(engine):
    with engine.begin() as conn:
        db.store_rates(conn, "cba", CAT, records(), T0)
        res = db.store_rates(conn, "cba", CAT, records(), T0 + timedelta(days=1))
    assert (res.new, res.changed, res.unchanged, res.withdrawn) == (0, 0, len(records()), 0)


def test_a_rate_cut_is_recorded_once(engine):
    recs = records()
    cut = [replace(recs[0], rate=recs[0].rate - Decimal("0.0025"))] + recs[1:]
    with engine.begin() as conn:
        db.store_rates(conn, "cba", CAT, recs, T0)
        res = db.store_rates(conn, "cba", CAT, cut, T0 + timedelta(days=1))
        changes = conn.execute(select(db.rate_changes)).all()
        current = conn.execute(select(db.rates.c.rate).where(db.rates.c.key == recs[0].key)).scalar_one()
    assert res.changed == 1
    assert len(changes) == 1
    assert changes[0].old_rate == Decimal("0.0659") and changes[0].new_rate == Decimal("0.0634")
    assert current == Decimal("0.0634")


def test_missing_rates_are_withdrawn_only_after_a_complete_read(engine):
    recs = records()
    with engine.begin() as conn:
        db.store_rates(conn, "cba", CAT, recs, T0)
        partial = db.store_rates(conn, "cba", CAT, recs[1:], T0, complete=False)
        assert partial.withdrawn == 0
        full = db.store_rates(conn, "cba", CAT, recs[1:], T0, complete=True)
        active = conn.execute(select(db.rates.c.active).where(db.rates.c.key == recs[0].key)).scalar_one()
    assert full.withdrawn == 1
    assert active is False


def test_rate_conditions_refresh_without_changing_keys_or_history(engine):
    category = "TRANS_AND_SAVINGS_ACCOUNTS"
    winners = "Available only to eligible winners of the Interesting Rates Competition."
    new = {"rateApplicabilityType": "NEW_ACCOUNTS"}
    fixed = {
        "depositRateType": "FIXED",
        "rate": "0.115",
        "additionalValue": "P1Y",
        "tiers": [{"name": "First"}, {"name": "Second"}],
    }
    product = {
        "productId": "easy",
        "name": "Easy Saver",
        "productCategory": category,
        "eligibility": [{"eligibilityType": "MIN_AGE", "additionalValue": "18"}],
        "depositRates": [
            fixed,
            {
                "depositRateType": "BONUS",
                "rate": ".02",
                "additionalValue": "Grow your balance",
                "additionalInfo": "x" * 400,
            },
        ],
    }
    before, _ = normalise_product("cba", product)
    fixed["additionalInfo"] = winners
    fixed["applicabilityConditions"] = [{"rateApplicabilityType": "OTHER", "additionalInfo": winners}]
    fixed["tiers"][0]["applicabilityConditions"] = [new, new]
    after, _ = normalise_product("cba", product)
    assert [r.key for r in before] == [r.key for r in after]
    with engine.begin() as conn:
        db.store_rates(conn, "cba", category, before, T0)
        assert db.store_rates(conn, "cba", category, after, T0 + timedelta(days=1)).unchanged == 3
        assert conn.execute(select(db.rate_changes)).all() == []
        stored = conn.scalar(select(db.rates.c.conditions).where(db.rates.c.key == before[0].key))
    assert stored == ["Min age: 18", winners, "New accounts"]
    assert after[1].conditions == ("Min age: 18", winners)
    assert after[2].conditions == ("Min age: 18", "x" * 300, "Grow your balance")

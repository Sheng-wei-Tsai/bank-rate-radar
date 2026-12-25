"""Run with uv run --group demo python demo/check_trends.py (requires Chrome)."""

from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from tempfile import TemporaryDirectory

from playwright.sync_api import expect, sync_playwright
from record import local_server
from sqlalchemy import create_engine

from bank_rate_radar import db
from bank_rate_radar.normalise import normalise_product

OUT = Path(__file__).resolve().parents[1] / "docs/proof/compare-banks"
OUT.mkdir(parents=True, exist_ok=True)


def check():
    with TemporaryDirectory() as folder:
        path = Path(folder) / "demo.db"
        engine = create_engine("sqlite:///" + str(path))
        db.create_schema(engine)
        now = datetime.now(UTC) - timedelta(minutes=5)
        cat = "RESIDENTIAL_MORTGAGES"
        with engine.begin() as c:
            for brand in [
                "Example Bank",
                "Sample Mutual",
                "Test Bank",
                "Westpac",
                "CommBank",
                "ANZ",
                "NATIONAL AUSTRALIA BANK",
            ]:
                db.upsert_brand(c, brand, brand, "https://example.org")
                db.mark_brand(c, brand, now, None)
                if brand in ["Westpac", "CommBank", "ANZ", "NATIONAL AUSTRALIA BANK"]:
                    series = {
                        "ANZ": [589, 589, 599, 599, 604, 604, 599],
                        "CommBank": [612, 602, 602, 607, 607, 607, 615],
                        "Westpac": [610, 610, 605, 605, 595],
                        "NATIONAL AUSTRALIA BANK": [620],
                    }[brand]
                    for i, value in enumerate(series):
                        records, _ = normalise_product(
                            brand,
                            {
                                "productId": "example",
                                "name": "Demo loan · simulated rates",
                                "productCategory": cat,
                                "lendingRates": [
                                    {
                                        "lendingRateType": "FIXED",
                                        "rate": "0.055",
                                        "loanPurpose": "INVESTMENT",
                                        "repaymentType": "INTEREST_ONLY",
                                    },
                                    {
                                        "lendingRateType": "VARIABLE",
                                        "repaymentType": "PRINCIPAL_AND_INTEREST",
                                        "rate": str(Decimal(value) / 10000),
                                        "loanPurpose": "OWNER_OCCUPIED",
                                    },
                                ],
                            },
                        )
                        db.store_rates(c, brand, cat, records, now - timedelta(days=14 * (len(series) - 1 - i)))
                    continue
                for days, rate in (
                    [
                        (160, 610),
                        (125, 600),
                        (95, 620),
                        (75, 610),
                        (60, 590),
                        (45, 600),
                        (30, 615),
                        (19, 605),
                        (9, 595),
                        (3, 625),
                        (0, 615),
                    ]
                    if brand == "Example Bank"
                    else ([(90, 640), (0, 640)] if brand == "Sample Mutual" else [(0, 640)])
                ):
                    records, _ = normalise_product(
                        brand,
                        {
                            "productId": "p",
                            "name": "Everyday Home Loan",
                            "productCategory": cat,
                            "lendingRates": [
                                {
                                    "lendingRateType": "VARIABLE",
                                    "loanPurpose": "OWNER_OCCUPIED",
                                    "rate": str(Decimal(rate) / 10000),
                                }
                            ],
                        },
                    )
                    db.store_rates(c, brand, cat, records, now - timedelta(days=days))
        with local_server(path) as url, sync_playwright() as pw:
            b = pw.chromium.launch(channel="chrome")
            page = b.new_page(viewport={"width": 1000, "height": 970})
            page.on("pageerror", lambda e: print(e))
            page.goto(url)
            page.click("#tab-changes")
            page.locator(".bank-picker select").first.wait_for()
            bank = page.locator("#trends select").first
            bank.select_option("Example Bank")
            dots = page.locator("#trends circle")
            expect(dots).to_have_count(12)
            for name, col in [("rise", "rgb(180, 35, 24)"), ("fall", "rgb(11, 110, 79)")]:
                expect(page.locator("#changes ." + name).first).to_have_css("color", col)

            page.locator("main").screenshot(path=OUT / "weekly.png")
            page.set_viewport_size({"width": 390, "height": 844})
            page.locator("#trends select").nth(2).select_option("month")
            expect(page.locator("#trends circle").first).to_be_visible()
            expect(page.locator("#trends circle")).not_to_have_count(12)
            assert 5 <= dots.count() <= 7
            assert "null" not in page.locator(".trend-value").inner_text()
            assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
            page.locator("main").screenshot(path=OUT / "monthly.png")
            page.locator("#trends select").first.select_option("Sample Mutual")
            expect(page.locator(".trend-value")).to_contain_text("6.40%")
            expect(page.locator(".trend-value")).to_contain_text("Unchanged")
            assert "null" not in page.locator(".trend-value").inner_text()
            page.locator("#trends select").first.select_option("Test Bank")
            page.get_by_text("One period recorded", exact=False).wait_for()
            page.locator("#trends select").nth(1).select_option("TERM_DEPOSITS")
            page.get_by_text("No active offers", exact=False).wait_for()
            print("PASS: 12 weeks, monthly, arrow colours, mobile width, bank switch, single period, empty category")
            page.get_by_label("Category").select_option(cat)
            bank.select_option("ANZ")
            page.locator("#trends select").nth(2).select_option("week")
            add = page.get_by_role("button", name="+ Add bank")
            add.click()
            add.click()
            page.locator(".bank-picker select").nth(2).select_option("Westpac")
            expect(page.locator(".legend .bank-name")).to_have_count(3)
            expect(page.locator("#trends svg g")).to_have_count(3)
            expect(page.locator("#trends svg .series-2 circle")).to_have_count(9)
            assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
            expect(page.locator(".legend .bank-icon").first).to_have_css("font-size", "0px")
            page.locator("#trends").screenshot(path=OUT / "mobile.png")
            page.set_viewport_size({"width": 1040, "height": 960})
            page.locator("#trends").screenshot(path=OUT / "desktop.png")
            add.click()
            expect(add).to_be_disabled()
            page.locator(".bank-picker select").last.select_option("NATIONAL AUSTRALIA BANK")
            expect(page.locator("#trends svg .series-3 circle")).to_have_count(1)
            page.locator("#trends select").nth(2).select_option("month")
            expect(page.locator("#trends svg .series-0 circle")).not_to_have_count(12)
            page.get_by_role("button", name="Remove").first.click()
            expect(page.locator(".legend .bank-name")).to_have_count(3)
            expect(add).to_be_enabled()
            offer = page.locator("#trends .filters label:last-child select").first
            expect(offer.locator("option:checked")).to_contain_text("principal and interest")
            offer.select_option(index=0)
            expect(page.locator("#trends .warning")).to_contain_text("Different rate types")
            print("PASS: bank logos, 4 banks, mixed history lengths, weekly/monthly, remove, mobile")
            b.close()


if __name__ == "__main__":
    check()

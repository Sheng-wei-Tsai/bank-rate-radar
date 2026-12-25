"""Browser regression for the loan shortlist using fictional offers and local SQLite."""

from datetime import UTC, datetime, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory

from playwright.sync_api import expect, sync_playwright
from record import local_server
from sqlalchemy import create_engine

from bank_rate_radar import db
from bank_rate_radar.normalise import normalise_product


def seed(path):
    engine = create_engine(f"sqlite:///{path}")
    db.create_schema(engine)
    category = "RESIDENTIAL_MORTGAGES"
    now = datetime.now(UTC)
    with engine.begin() as conn:
        for bank, product, rate in [
            ("Example Bank", "Simple 80LVR", "0.06"),
            ("Sample Mutual", "Flexible Home", "0.062"),
            ("Demo Bank", "Starter 60LVR", "0.05"),
        ]:
            db.upsert_brand(conn, bank, bank, "https://example.org")
            db.mark_brand(conn, bank, now, None)
            for days in [90, 35, 0]:
                rows, _ = normalise_product(
                    bank,
                    dict(
                        productId="home",
                        name=product,
                        productCategory=category,
                        lendingRates=[
                            dict(
                                lendingRateType="VARIABLE",
                                rate={90: "0.064", 35: "0.061"}.get(days, rate),
                                loanPurpose="OWNER_OCCUPIED",
                                repaymentType=mode,
                            )
                            for mode in ["PRINCIPAL_AND_INTEREST", "INTEREST_ONLY"]
                        ],
                    ),
                )
                db.store_rates(conn, bank, category, rows, now - timedelta(days=days))
    engine.dispose()


def check():
    out = Path(__file__).resolve().parents[1] / "docs/proof/loan-fit"
    out.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory() as folder:
        path = Path(folder) / "test.db"
        seed(path)
        with local_server(path) as url, sync_playwright() as pw:
            browser = pw.chromium.launch(channel="chrome")
            page = browser.new_page(viewport={"width": 1040, "height": 1080})
            requests = []
            page.on("request", lambda request: requests.append(request.url))
            page.goto(url)
            assert page.locator("#budget input[name]").count() == 0
            page.click(".budget summary")
            page.fill("#price", "750000")
            page.fill("#deposit", "750000")
            page.click("#budget [type=submit]")
            assert page.locator("#deposit").evaluate("e=>!e.validity.valid")
            page.fill("#deposit", "150000")
            page.click("#budget [type=submit]")
            loans = page.locator("#loans")
            expect(loans.locator(".payment")).to_have_count(2)
            for phrase in ["$3,597/month", "$35,800", "+$1,201 vs #1", "inferred from name", "LVR limit unknown"]:
                expect(loans).to_contain_text(phrase)
            expect(page.locator("#estimate")).to_contain_text("80% LVR")
            page.locator("main").screenshot(path=out / "desktop.png")
            page.set_viewport_size({"width": 390, "height": 844})
            loans.locator(".row > summary").first.click()
            loans.locator(".history > summary").first.click()
            expect(loans.locator("circle")).to_have_count(12)
            loans.locator(".history select").first.select_option("month")
            expect(loans.locator("circle")).not_to_have_count(12)
            expect(loans.locator(".trend-value")).to_contain_text("6.00%")
            assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
            page.locator("main").screenshot(path=out / "mobile.png")
            page.select_option("[name=repayment_type]", "INTEREST_ONLY")
            expect(loans).to_contain_text("$3,000/month")
            expect(loans).to_contain_text("$36,000")
            page.fill("#deposit", "300000")
            page.click("#budget [type=submit]")
            expect(loans.locator(".payment")).to_have_count(3)
            assert all("750000" not in r and "150000" not in r for r in requests)
            page.click("#budget [type=reset]")
            expect(loans.locator(".payment")).to_have_count(0)
            expect(page.locator("[name=lvr]")).to_be_visible()
            browser.close()
            print("PASS: LVR, validation, payments, year-one interest, history, mobile, interest only, privacy, reset")


if __name__ == "__main__":
    check()

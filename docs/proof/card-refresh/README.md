# Daily card checks

Chrome at 1440 × 960 and 390 × 844, cropped to Cards. The local preview used the output of a live read-only check on 25 December 2026. No AWS access. The simulated pair uses a 30-day-old Coles No Annual Fee review and a conflicting Coles Rewards review. Both are excluded from ranking. A separate HTTP 503 check paused all estimates without reloading bundled fees.

| Local run | Desktop | Mobile |
| --- | --- | --- |
| Issuer responses | [Desktop](desktop.png) | [Mobile](mobile.png) |
| Simulated expiry and conflict | [Desktop](desktop-simulated.png) | [Mobile](mobile-simulated.png) |

The daily Lambda writes private `card-terms.json` separately from SQLite. Only the ingest role can write that key. The API reads it on demand with no cached fallback. Ordinary local previews use the dated manual baseline. Each successful full comparison advances only its own Brisbane date. Source errors preserve previous terms for less than 30 days from verification. A mismatch stays paused across subsequent failures until fully verified.

- HSBC checks the [account page](https://www.hsbc.com.au/accounts/products/everyday-global/) including both fee tables, the [issuer footnotes](https://www.hsbc.com.au/content/hsbc/au/en_au.dpws-footnotes.json) and the [full contract](https://www.hsbc.com.au/content/dam/hsbc/au/docs/accounts/transaction-savings-terms-and-conditions.pdf), including pages 10–12. A calculator shell cannot certify cashback.
- [Bankwest Zero Platinum](https://www.bankwest.com.au/credit-cards/no-annual-fee) uses its exact CDR product, with no rewards assumed. Only a single unconditional FX rate may vary, and only if the free-FX feature agrees. Annual fee changes would contradict the reviewed product description.
- Both Coles CDR details provide structured fees and identify Flybuys. Neither establishes the caps, rounding, exclusions or redemption. [Rewards terms](https://www.coles.com.au/content/dam/coles/coles-financial-services/credit-cards/documents-and-forms/pdfs/coles-mastercard-rewards-terms-and-conditions.pdf), the product pages and [Flybuys](https://help.flybuys.com.au/hc/en-gb/articles/16864162945423-What-are-Flybuys-Dollars) returned 403 to the local HTTP client. The job therefore checks CDR for conflicts only. Neither Coles card can renew automatically with these sources.

The fixed HTTPS URLs and reviewed SHA-256 digests are in `src/bank_rate_radar/card_terms.py`. CDR requests use x-v 8 and x-min-v 1. A harmless copy or PDF packaging change can also pause a card. Review changed documents and calculator assumptions together before replacing a digest. Never regenerate digests on schedule.

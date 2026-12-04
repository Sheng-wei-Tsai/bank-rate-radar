# Bank Rate Radar

Tracks Australian home-loan and savings rates straight from the banks' own
**Consumer Data Right (CDR)** product APIs, stores every rate change, and
serves comparisons through a small API.

Every Australian bank must publish its products and rates through the CDR
"product reference data" APIs. They're public and free, but hard to use
across banks: each bank supports different API versions, names the same
things differently, and mixes rates that look comparable but aren't. This
project handles those differences and keeps a history, so you can ask
*"what's the cheapest owner-occupied variable rate at 80% LVR?"* or
*"which banks moved rates this week?"*

```
CDR Register ──► list of banks (115 brands)
      │
      ▼
each bank's /banking/products ──► product details ──► normalise ──► Postgres
   (version negotiation, paging,     (one row per rate, LVR band       rates + rate_changes
    retries, per-bank isolation)      and balance tier)                     │
                                                                            ▼
                                                                  FastAPI: /rates /changes
```

## What real bank data taught me

Everything below came from running the ingest against live bank APIs, not
from the spec. Each one has a test that uses saved real responses.

| Problem in the real data | What the code does |
|---|---|
| **Banks support different API versions per endpoint.** CommBank, Westpac, ING, Bendigo and BOQ serve the product *list* only at v5+ and product *detail* only at v7; some reject a version range outright with HTTP 406. | Ask with a range (`x-v` + `x-min-v`). On 406, retry once with the version the bank names in its `x-v` response header, then remember it per bank and endpoint ([`cdr.py`](src/bank_rate_radar/cdr.py)). |
| **The same tier has many names.** "LVR", "LVR up to 70%", "LVR above 70% to 80%", "Loan to Value Ratio", "…max LVR 80% fixed rate". An exact match let 70%-band rates through for an 80% borrower. | Classify tiers at ingest (`tier_kind`: LVR, BALANCE, OTHER) from unit + name ([`normalise.py`](src/bank_rate_radar/normalise.py)). |
| **Adjacent LVR bands share an edge** (0.70–0.80 and 0.80–0.95), so a borrower at exactly 80% matched two bands. | Treat a band's minimum as exclusive (except 0). Tested at 50%, 70%, 80%, 85% and 96%. |
| **Transaction accounts carry overdraft rates.** A naive "best savings rate" query ranked CommBank business accounts first at 17.93%: that's overdraft *interest charged*, not paid. | Deposit categories rank deposit rates only; lending categories rank lending rates. |
| **`additionalValue` changes meaning by rate type.** It's a duration (`P1Y`) for fixed and introductory rates, but a sentence of bonus conditions for BONUS rates. | Only ISO 8601 durations become `term`; text is never parsed as a term. |
| **Restricted offers look like normal ones.** Westpac's veterans-only loan (3.25%) has no structured flag; the restriction is free text under eligibility type `OTHER`. | Each rate carries its product's eligibility conditions in the API response. They're shown, not guessed at (see limitations). |

## Design choices

- **Store changes, not snapshots.** `rates` holds each rate's current value;
  `rate_changes` gets a row only when a rate moves. A daily run over
  unchanged data writes no history rows (tested: second run = 426 unchanged).
- **Stable rate identity.** Each rate gets a key from bank, product, rate type,
  purpose, repayment type, term and tier, so the same rate is tracked across
  runs even when the bank reorders its JSON.
- **Partial reads never withdraw rates.** If any product detail fails to load,
  that category is marked incomplete and nothing is marked inactive. Rates are
  only withdrawn after a complete read.
- **One bank failing never stops the others.** Banks are read concurrently;
  each failure is recorded on that bank (`/brands` shows `last_error`).
- **Polite by default.** At most 4 product-detail requests in flight per bank,
  exponential backoff on 429/5xx, `Retry-After` honoured.
- **Values are validated, not guessed.** Rates outside 0–1 (e.g. a bank sending
  `6.5` for 6.5%) are skipped and counted, never rescaled.

## Run it

```bash
uv sync
uv run pytest                      # 27 tests, SQLite, no network
docker compose up -d db api        # Postgres + API on :8000
docker compose run --rm ingest --brands "CommBank,Westpac"
open http://localhost:8000/docs
```

Without Docker, point `RADAR_DATABASE_URL` at any Postgres (or `sqlite:///radar.db`)
and run `uv run radar-ingest --brands CommBank,Westpac` and
`uv run uvicorn bank_rate_radar.api:app`.

## API

| Endpoint | What it answers |
|---|---|
| `GET /rates?loan_purpose=OWNER_OCCUPIED&repayment_type=PRINCIPAL_AND_INTEREST&rate_type=VARIABLE&lvr=0.8` | Cheapest matching home-loan rates at 80% LVR |
| `GET /rates?rate_type=FIXED&term=P2Y` | 2-year fixed rates |
| `GET /rates?category=TRANS_AND_SAVINGS_ACCOUNTS` | Highest savings rates (deposit rates only) |
| `GET /changes?days=7` | Every rate that moved in the last week, in basis points |
| `GET /rates/{key}/history` | One rate's full change history |
| `GET /brands` | Which banks were read, when, and any error |

## Tests and CI

- 27 tests: the CDR client (version negotiation, paging, retries), the
  normaliser on **real saved responses** from CommBank and ING, storage
  semantics, and ingest-to-API end to end against a fake CDR.
- CI runs the suite twice: on SQLite and on a real Postgres service. It also
  lints, checks formatting and builds the Docker image. CI never calls the banks.

## Known limitations

- **BONUS rates are shown as published.** The CDR standard doesn't say clearly
  whether a bonus `rate` is the total or the extra on top of the base rate,
  and banks differ.
- **Eligibility is free text.** There's no reliable way to filter out
  veterans-only or staff-only offers without guessing, so conditions are
  returned with each rate for a person to judge.
- **Comparison rates** are passed through as published and not recalculated.

## Next

- Scheduled daily ingest of all 115 brands (AWS: ECS Fargate scheduled task + RDS Postgres).
- A small front end with rate-change charts.
- Alerts when a bank moves its rates.

Data: Australian Consumer Data Right product reference data, published by
each bank. This project is independent and not affiliated with any bank.

<img src="src/bank_rate_radar/web/logo.svg" alt="" width="72">

# Bank Rate Radar

**Bank rates, straight from the banks.**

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

**Live (AWS Lambda, Sydney):** [rates page](https://pcvaw5j25zdp2wkfwloe6i66tq0xdivl.lambda-url.ap-southeast-2.on.aws/) · [API docs](https://pcvaw5j25zdp2wkfwloe6i66tq0xdivl.lambda-url.ap-southeast-2.on.aws/docs) ·
[cheapest owner-occupied variable at 80% LVR](https://pcvaw5j25zdp2wkfwloe6i66tq0xdivl.lambda-url.ap-southeast-2.on.aws/rates?loan_purpose=OWNER_OCCUPIED&repayment_type=PRINCIPAL_AND_INTEREST&rate_type=VARIABLE&lvr=0.8) ·
[rate changes this week](https://pcvaw5j25zdp2wkfwloe6i66tq0xdivl.lambda-url.ap-southeast-2.on.aws/changes?days=7). Refreshed daily from all 115 banks in the CDR Register (about 22,700 rates).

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
from the spec. Tests use saved responses and focused examples of bank wording.

| Problem in the real data | What the code does |
|---|---|
| **Banks support different API versions per endpoint.** CommBank, Westpac, ING, Bendigo and BOQ serve the product *list* only at v5+ and product *detail* only at v7; some reject a version range outright with HTTP 406. | Ask with a range (`x-v` + `x-min-v`). On 406, retry once with the version the bank names in its `x-v` response header, then remember it per bank and endpoint ([`cdr.py`](src/bank_rate_radar/cdr.py)). |
| **The same tier has many names.** "LVR", "LVR up to 70%", "LVR above 70% to 80%", "Loan to Value Ratio", "…max LVR 80% fixed rate". An exact match let 70%-band rates through for an 80% borrower. | Classify tiers at ingest (`tier_kind`: LVR, BALANCE, OTHER) from unit + name ([`normalise.py`](src/bank_rate_radar/normalise.py)). |
| **Mortgage tiers can omit “LVR”.** Border Bank calls one “OO PI V 80-98”. | Treat residential mortgage percentage tiers as LVR bands at read time. |
| **Banks use two percentage scales.** Woolworths Team Bank publishes 1–75 for 1%–75%. | If either bound exceeds 1.5, divide both by 100 for filtering and display. |
| **Some banks put the LVR limit only in the product name.** Unity Bank's "Momentum Home Loan 60LVR" ranked second for an 80% borrower. BCU, P&N, Hume and others do the same. | When filtering by LVR, read the band from the name if the rate has no LVR tier. |
| **Adjacent LVR bands share an edge** (0.70–0.80 and 0.80–0.95), so a borrower at exactly 80% matched two bands. | Treat a band's minimum as exclusive (except 0). Tested at 50%, 70%, 80%, 85% and 96%. |
| **Transaction accounts carry overdraft rates.** A naive "best savings rate" query ranked CommBank business accounts first at 17.93%: that's overdraft *interest charged*, not paid. | Deposit categories rank deposit rates only; lending categories rank lending rates. |
| **`additionalValue` changes meaning by rate type.** It's a duration (`P1Y`) for fixed and introductory rates, but a sentence of bonus conditions for BONUS rates. | Only ISO 8601 durations become `term`; text is never parsed as a term. |
| **Banks spell the same fixed term differently.** For three years, 49 banks used `P3Y` and 21 used `P36M`. Matching only `P3Y` missed 484 home-loan rates. | Match whole years to equivalent months and treat `P365D` as one year. Show one label per period and keep the bank's original term in the API response. |
| **Running all 115 banks found more.** Two Register entries (RACQ, Traditional Credit Union) have only an `interimId`, and that one missing field stopped every bank's ingest. | Fall back to `interimId`; any unexpected error is now that bank's failure only. |
| **Banks ignore the category filter.** AMP listed home loans under `TERM_DEPOSITS`, so the same rate was stored twice. | Keep only products whose own `productCategory` matches the request. |
| **Banks reorder their lists between requests.** MoveBank's twin fixed rates (same fields, different values) swapped keys, faking 26 rate changes a minute apart. | Number twin rates in a stable order, not listing order. A repeat run now reports 0 false changes. |
| **Some published rates are impossible.** Traditional Credit Union lists savings rates of 25%, 50% and 100%. | Skip deposit rates over 15% and loan rates over 50%, and count them. |
| **Restricted offers look like normal ones.** Westpac's veterans-only loan (3.25%) has no structured flag; the restriction is free text under eligibility type `OTHER`. | The page hides likely restricted offers by default. Open a row to read the bank's conditions. |
| **Bankwest Easy Saver listed 11.5% as a fixed deposit rate.** The competition-winner restriction appeared on the rate and tier, outside product eligibility. | Keep both sources of conditions, flag likely restricted offers and warn on deposit rates above 8%. |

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
- **Values are validated, not guessed.** Implausible rates (above 50% for loans or
  15% for deposits, e.g. a bank sending `6.5` for 6.5%, or Traditional Credit Union's
  published 25–100% savings rates) are skipped and counted, never rescaled.

## Run it

```bash
uv sync --all-extras
uv run pytest                      # 62 tests, SQLite, no network
docker compose up -d db api        # Postgres + API on :8000
docker compose run --rm ingest --brands "CommBank,Westpac"
open http://localhost:8000/docs
```

Without Docker, point `RADAR_DATABASE_URL` at any Postgres (or `sqlite:///radar.db`)
and run `uv run radar-ingest --brands CommBank,Westpac` and
`uv run uvicorn bank_rate_radar.api:app`.

## Deploy to AWS for about $0 a month

```
EventBridge Scheduler (6am Brisbane) ──► ingest Lambda ──► S3: radar.db (SQLite, versioned)
                                                                  │ re-downloaded only when it changes
                       anyone ──► Lambda function URL ──► API Lambda (FastAPI via Mangum, read-only)
```

The data is small (a few MB for every Australian bank) and has exactly one
writer, once a day. So the database is a single SQLite file in S3 rather than a
database server. That removes the parts of a typical AWS setup that cost money
even when idle: RDS, a NAT gateway, a load balancer. The API is a Lambda
function URL, which unlike API Gateway is free. The same code runs on Postgres
in Docker and CI.

| Piece | Choice | Why |
|---|---|---|
| Database | SQLite object in S3, versioned, old versions kept 30 days | One writer a day; every upload is also a backup |
| Ingest | Lambda, 15 min limit, retries off, stops early to save its work | All 115 banks take under 2 minutes; a timed-out run still uploads what it stored |
| API | Lambda function URL, read-only SQLite copy in `/tmp` | Checks S3 at most every 5 minutes; keeps serving its copy if S3 is unreachable |
| Cost guard | AWS Budgets email at 50% of US$5, and on forecast over | Surprises show up early |
| Logs | 14-day retention | Unlimited retention is the classic slow cost leak |

```bash
aws configure                      # or aws sso login
ALERT_EMAIL=you@example.com deploy/deploy.sh
aws lambda invoke --function-name bank-rate-radar-ingest --invocation-type Event /dev/null   # first load
```

`deploy/build.sh` fetches Linux arm64 wheels with uv, so no Docker is needed.
To remove everything: `aws cloudformation delete-stack --stack-name bank-rate-radar`,
then delete the data bucket (kept on purpose, it holds the rate history).

AWS is the only host. `vercel.json` turns off Vercel's automatic Git deployments,
because a connected Vercel project would try to build the API without its data.

## API

| Endpoint | What it answers |
|---|---|
| `GET /rates?loan_purpose=OWNER_OCCUPIED&repayment_type=PRINCIPAL_AND_INTEREST&rate_type=VARIABLE&lvr=0.8` | Cheapest matching home-loan rates at 80% LVR |
| `GET /rates?rate_type=FIXED&term=P2Y` | 2-year fixed rates |
| `GET /rates?category=TRANS_AND_SAVINGS_ACCOUNTS` | Highest savings rates (deposit rates only) |
| `GET /changes?days=7` | Every rate that moved in the last week, in basis points |
| `GET /rates?include_restricted=false&one_per_product=true` | Exclude likely restricted offers and keep the best matching rate per brand and product name before applying `limit`. Defaults are `include_restricted=true` and `one_per_product=false`. |
| `GET /rates?include_special=false` | Exclude special-purpose home loans before grouping and limiting. By default (`true`), matching loans carry a `purpose_note` label. Other rows return `null` for this field. |
| `GET /rates/{key}/history` | One rate's full change history |
| `GET /brands` | Which banks were read, when, and any error |
| `GET /` | The web page: home loans, savings, term deposits and rate changes |

Each `/rates` row includes `conditions` from the product, rate and tier,
`restricted` (likely restricted access), `unusual` (deposit rate strictly above
8%) and `more_rates` (other matching rows for that brand and product name
after filtering, before grouping and limiting).

## Web page

One HTML file, one script, one stylesheet, served by the same API (no build step,
no framework). Bank data is untrusted input from 115 sources, so the page only
ever sets it as text, and a strict Content-Security-Policy (no inline script, own
origin only) backs that up. Tests enforce both. Lending rates of 0% (fee-assistance
products) are left out of rankings.

A short video walkthrough for pull requests is recorded with Playwright:

```bash
uv run --group demo playwright install chromium        # once per machine
uv run --group demo python demo/record.py --db radar.db
```

## Tests and CI

- 62 tests: the CDR client (version negotiation, paging, retries), the
  normaliser on **real saved responses** from CommBank and ING, storage
  semantics, ingest-to-API end to end against a fake CDR, and the AWS Lambda
  handlers against a mocked S3 (moto).
- CI runs the suite twice: on SQLite and on a real Postgres service. It also
  lints, checks formatting, builds the Docker image and the Lambda bundle, and
  validates the CloudFormation template. CI never calls the banks.

## Known limitations

- **BONUS rates are shown as published.** The CDR standard doesn't say clearly
  whether a bonus `rate` is the total or the extra on top of the base rate,
  and banks differ.
- **Eligibility can be hard to spot.** The page hides likely restricted offers
  and special-purpose home loans by default. Loan purpose labels rely only on
  product and tier names. Club and community deposits need evidence of group
  eligibility in the conditions, without a natural person or maximum age entry.
  These checks can miss restrictions or hide open offers. Check with the bank.
- **LVR bands can be missing.** If neither the tier nor the product name gives
  a usable band, the rate matches any requested LVR.
- **Comparison rates** are passed through as published and not recalculated.

## Next

- A small front end with rate-change charts.
- Alerts when a bank moves its rates.

Data: Australian Consumer Data Right product reference data, published by
each bank. This project is independent and not affiliated with any bank.

<img src="src/bank_rate_radar/web/logo.svg" alt="" width="72">

# Bank Rate Radar

Compare Australian home loans against your deposit, track savings and term deposit rates, or estimate what a card could earn on your weekly shop. Rates come from public Consumer Data Right (CDR) APIs.

**[Try Bank Rate Radar](https://pcvaw5j25zdp2wkfwloe6i66tq0xdivl.lambda-url.ap-southeast-2.on.aws/)** · [API docs](https://pcvaw5j25zdp2wkfwloe6i66tq0xdivl.lambda-url.ap-southeast-2.on.aws/docs) · [Bank coverage and errors](https://pcvaw5j25zdp2wkfwloe6i66tq0xdivl.lambda-url.ap-southeast-2.on.aws/brands) · [How ranking works](docs/product-story.md)

[Run locally](#run-it) · [AWS deployment](#aws-deployment) · [Tests and CI](#tests-and-ci) · [Known limitations](#known-limitations)

## Which loans fit a 20% deposit?

Enter a **$750,000 property price** and a **$150,000 deposit** under **Home loans → Estimate repayments**. The browser calculates a $600,000 loan and sends only the 80% loan-to-value ratio (LVR) alongside the selected filters. Compare estimated monthly repayments and first-year interest, then open a result to check its conditions and rate history.

A 5% offer capped at 60% LVR should never outrank a qualifying 6% offer for this buyer. [Run the two-offer example](docs/product-story.md) to see why filtering before ranking matters.

![A fictional $600,000 loan compared across two offers](docs/proof/loan-fit/desktop.png)

## How have rates moved?

In **Rate changes**, select a bank and an offer. Use **+ Add bank** to compare up to four offers across 12 weekly or monthly periods. Check the term, repayment type and tier before comparing. Red ▲ means the rate rose, green ▼ means it fell.

![Three simulated home loans shown on a shared weekly timeline](docs/proof/compare-banks/desktop.png)

Both screenshots use fictional rates. [Mobile view](docs/proof/compare-banks/mobile.png) · [Example with public API data](docs/proof/compare-banks/live-api.png)

## Why does each card have two dates?

Which card would I use for groceries? I could look up the fees for two Coles cards through the bank's API, but I couldn't verify how many Flybuys points I'd earn on the same weekly shop. That put me in a bind. A successful API call could make an old estimate look current.

That's why you'll see two dates under **Cards**. **Last attempt** tells you when the job ran. **Verified** only moves forward after a full check. HSBC and Bankwest can pass automatically. Coles still needs a manual rewards review.

A mismatch pauses that card immediately. When the job can't reach a source, you can still see the last estimate until it's 30 days old, along with a warning that the check was incomplete.

[See a paused card on mobile](docs/proof/card-refresh/mobile-simulated.png) · [Check the sources and limits](docs/proof/card-refresh/README.md) · [Read the tests](tests/test_card_terms.py)

## Where the data comes from

The daily job discovers brands through the CDR Register. The register listed 115 brands on 25 December 2026. Successful reads vary by day. Check the [status endpoint](https://pcvaw5j25zdp2wkfwloe6i66tq0xdivl.lambda-url.ap-southeast-2.on.aws/brands) for each bank's last read and any error.

```text
CDR Register → bank APIs → normalise products and tiers → current rates + changes
                                                                ↓
                           browser ← FastAPI ← SQLite on S3 (AWS) or PostgreSQL (Docker)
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
uv run --all-extras pytest -q       # SQLite, no live bank requests
docker compose up -d db api        # Postgres + API on :8000
docker compose run --rm ingest --brands "CommBank,Westpac"
open http://localhost:8000/docs
```

Without Docker, point `RADAR_DATABASE_URL` at any Postgres (or `sqlite:///radar.db`)
and run `uv run radar-ingest --brands CommBank,Westpac` and
`uv run uvicorn bank_rate_radar.api:app`.

## AWS deployment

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
| Ingest | Lambda, 15 min limit, retries off, stops early to save its work | Stops before the execution deadline to upload completed work |
| API | Lambda function URL, read-only SQLite copy in `/tmp` | Checks S3 at most every 5 minutes; keeps serving its copy if S3 is unreachable |
| Card terms | The daily Lambda writes a separate private `card-terms.json` in S3 | The API reads it on request. Run the first ingest after deployment to populate it. |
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
| `GET /changes?days=7` | Recent changes in basis points, subject to the result limit |
| `GET /rates?include_restricted=false&one_per_product=true` | Exclude likely restricted offers and keep the best matching rate per brand and product name before applying `limit`. Defaults are `include_restricted=true` and `one_per_product=false`. |
| `GET /rates?include_special=false` | Exclude special-purpose home loans before grouping and limiting. By default (`true`), matching loans carry a `purpose_note` label. Other rows return `null` for this field. |
| `GET /rates/{key}/history` | One rate's full change history |
| `GET /trend-products?brand_id={id}&category=RESIDENTIAL_MORTGAGES` | Active offers and tiers for a brand from `/brands` |
| `GET /rates/{key}/history?interval=week` | Up to 12 period-end observations. Use `month` for monthly data |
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

- 63 pytest cases cover the CDR client (version negotiation, paging, retries), the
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
- **Estimates** assume a constant advertised rate for the first year and exclude fees. Interest-only figures cover interest payments during that period.
- **History** carries forward the last known rate between changes. A flat line does not establish that every daily read succeeded. A single period appears as one point.

## Browser checks

With Chrome installed, run these against local fixtures. They generate screenshots under `docs/proof/`.

```sh
uv run --group demo python demo/check_loan_fit.py
uv run --group demo python demo/check_trends.py
```

Data: Australian Consumer Data Right product reference data, published by
each bank. This project is independent and not affiliated with any bank.

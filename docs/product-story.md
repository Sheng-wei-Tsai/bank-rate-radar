# Why a 6% loan can rank ahead of a 5% loan

A buyer has a $150,000 deposit on a $750,000 home. They need to borrow $600,000, so their loan-to-value ratio (LVR) is 80%. Which offer should appear first?

| Fictional offer | Published rate | At 60% LVR | At 80% LVR |
| --- | ---: | --- | --- |
| Momentum Home Loan 60LVR | 5.00% | First result | Outside the limit |
| Home Loan 60–80LVR | 6.00% | Outside the band | First result |

The tricky part is that the bank can put the limit in the product name and leave the structured fields empty. A query that sorts by rate and takes one row before checking eligibility can return the 5% offer or nothing at all.

## Reproduce the ranking

From the project root, run the [two-offer example](../demo/interview_lvr.py). It uses an in-memory SQLite database and calls the same FastAPI endpoint as the website. Once dependencies are installed, the demo runs offline.

```sh
uv sync --extra lambda
.venv/bin/python demo/interview_lvr.py
```

```text
60% LVR | 5.00% | Momentum Home Loan 60LVR - Owner Occupied
80% LVR | 6.00% | Home Loan 60-80LVR - Owner Occupied
```

## How the decision works

1. Prefer the bank's structured tier. If it is missing, look for a recognisable LVR range in the product name.
2. At a shared boundary, include the upper end of the lower band. This keeps a borrower at exactly 60% from matching both tiers.
3. Apply the filter before grouping and limiting. The example asks for just one result, which makes the order of operations easy to test.

The [API implementation](../src/bank_rate_radar/api.py) labels inferred limits. An unknown limit stays visible with a warning. A match is a reason to investigate the offer, not a lending decision.

## What the tests establish

- [Ranking tests](../tests/test_ingest_and_api.py) cover conflicting names and structured tiers, boundary values and filtering before the result limit.
- [Storage tests](../tests/test_store.py) check that incomplete reads do not withdraw offers. The trade-off is that older rates may remain visible.
- [Identity tests](../tests/test_registry_quirks.py) reverse two similar offers in a response and check that their rates stay attached to the same keys.

These checks establish behaviour on specific inputs. To measure user impact, a useful next test would ask borrowers to identify the suitable offer and explain which conditions still need confirmation. Measure incorrect selections and time to a shortlist.

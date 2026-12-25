# Home loan comparison

Give a borrower one path from property budget to a shortlist and a rate history.

1. Keep the existing LVR presets. Optionally compute exact LVR locally from price and deposit. Send only the ratio. Reject invalid scenarios.
2. Use the existing ranking rules. Show the matching band, its source, missing limits and last observation. Estimate monthly payments and first-year interest versus the first displayed row at a constant advertised rate, excluding fees. Handle interest-only separately.
3. Load the existing weekly/monthly chart by exact rate key on demand. No new service, database, login or tracking.
4. Verify with synthetic offers at LVR boundaries, invalid input, unknown limits, interest-only, history and mobile layout. Save proof and run the suite.

# Bank comparison
Reuse the existing rate-history API. Keep single-bank mode and add up to four independent offers in the same category. Align by Brisbane week/month, mark individual observations and leave gaps outside recorded history. Include a readable table. Use local brand icons from the CDR register with initials for missing assets. Verify mobile and desktop with synthetic histories, changes of period and removal.

The local icon sheet uses 101 CDR register logoUri images, 13 bank site icons (including cached favicons), and the Gateway Bank mark from https://www.productreview.com.au/listings/gateway-bank. The gallery is keyed by brand name. Unknown brands fall back to initials. The live-api screenshot uses the public API with the local frontend. Other comparison screenshots use synthetic data.

# Data quality and trust
- In this worktree only, address three related issues with minimal changes. Keep the current Python/FastAPI, vanilla JS and AWS setup. No new services, schema changes or dependencies.
- Daily public CDR ingest had 15 failures (6 HTTP 404, 3 HTTP 502, 5 connect errors, 1 read timeout). Inspect existing retry paths. Improve recovery where safe and bounded, avoid retrying permanent errors, preserve isolation, partial-read safeguards and time budget. Use offline fixtures. No promises about external outages.
- When an LVR is requested, prioritise known matching bands ahead of unknown limits BEFORE grouping and limiting, preserve rate sorting within each group. Clearly distinguish unknown eligibility, inferred limits and bank tiers in the UI. Never promise approval. Keep savings and unfiltered queries unchanged.
- Show prominent stale or unknown last-seen notices in ranked offers using Brisbane dates, daily refresh at 06:00 local. Avoid false stale before expected refresh. Explain grouping in the existing English UI. Add targeted regression tests and use existing demo tools if helpful.
- No deployment, remote changes, account access, live ingest, further agents, PM actions or handoff edits. Leave changes for Codex to review, test, capture screenshots and commit.

# Australian cards
1. Check issuer terms and record dated purchase rules and sources locally.
2. Add a Cards tab comparing annual net value for groceries, local and foreign online purchases and travel. Keep budgets in the browser and omit unverified or expired estimates.
3. Test limits, fees, eligibility and freshness. Run lint, pytest and Chrome desktop/mobile checks with synthetic budgets.

# Card refresh
Use the daily ingest to check official sources against each card's complete reviewed terms. Persist independent states in private S3. Show dated warnings, pause conflicts and expire unavailable cards individually. Verify offline and capture local Chrome desktop and mobile proof. No remote writes.

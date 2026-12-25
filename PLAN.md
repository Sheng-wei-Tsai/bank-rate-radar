# Home loan comparison

Give a borrower one path from property budget to a shortlist and a rate history.

1. Keep the existing LVR presets. Optionally compute exact LVR locally from price and deposit. Send only the ratio. Reject invalid scenarios.
2. Use the existing ranking rules. Show the matching band, its source, missing limits and last observation. Estimate monthly payments and first-year interest versus the first displayed row at a constant advertised rate, excluding fees. Handle interest-only separately.
3. Load the existing weekly/monthly chart by exact rate key on demand. No new service, database, login or tracking.
4. Verify with synthetic offers at LVR boundaries, invalid input, unknown limits, interest-only, history and mobile layout. Save proof and run the suite.

# Bank comparison
Reuse the existing rate-history API. Keep single-bank mode and add up to four independent offers in the same category. Align by Brisbane week/month, mark individual observations and leave gaps outside recorded history. Include a readable table. Use local brand icons from the CDR register with initials for missing assets. Verify mobile and desktop with synthetic histories, changes of period and removal.

The local icon sheet uses 101 CDR register logoUri images, 13 bank site icons (including cached favicons), and the Gateway Bank mark from https://www.productreview.com.au/listings/gateway-bank. The gallery is keyed by brand name. Unknown brands fall back to initials. The live-api screenshot uses the public API with the local frontend. Other comparison screenshots use synthetic data.

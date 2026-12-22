# ESG Pulse Point — live data feed

`data.json` is the feed the ESG Pulse Point app reads. The app bundles its own
copy, then fetches this one over the network and uses it when it is newer.

## What is in data.json

| Key | Meaning |
|---|---|
| `asof` | Timestamp of the whole feed (IST) |
| `market.asof` | Trading day the prices belong to |
| `market.source` | Where the prices came from |
| `market.index` | Nifty 50: `v` close, `chg` percent |
| `market.items` | Per symbol: `p` close, `prev` previous close, `chg` percent |
| `events` | ESG events that move the score. Appended, never rewritten. |

## Updating prices

Prices come from **NSE Bhavcopy, the exchange's own end-of-day files**, reached
over NSE's public MCP endpoint. Run:

```bash
python3 update_prices.py              # update data.json in place
python3 update_prices.py --dry-run    # fetch and check, write nothing
```

Standard library only. Nothing to install.

The script refuses to write unless every check passes:

- every symbol in the feed got a usable quote (NSE returns a stub with no date
  for an unknown symbol, which counts as missing)
- all quotes carry the same trading date, and the index agrees with it
- that date is not older than the date already in the feed
- no close is zero or negative, and no stock moved more than 25 percent

Exit codes: `0` written, `1` a check failed, `2` NSE unreachable. On `1` or `2`
`data.json` is left exactly as it was, so a bad fetch can never poison the feed.

Expanding the company list means adding symbols to `market.items`; the script
picks them up automatically and batches them 50 at a time, which is NSE's limit
per call.

### Why not scrape a price site

Google Finance, stockanalysis.com, investing.com, tickertape and others serve
months-old figures with no visible date. One of them once returned a complete,
plausible 50-row table that was badly stale. Bhavcopy is the exchange's own
record and carries the trading date with every row.

## Events

`events` is append-only. Each entry is one ESG action or breach with the money
behind it, the stage it has reached, and a source link. The daily agent adds
events; it does not edit or delete existing ones.

Scored on official **BRSR** (Business Responsibility and Sustainability Report)
figures: Scope 1 and 2 emissions, revenue, capex and green capex share.

## Daily update

A scheduled task refreshes this repo once a day after market close. It runs
`update_prices.py` for prices, then scans for ESG news and appends any
qualifying event. A tax demand or a disputed claim is not a breach; a levied
penalty with a published order is.

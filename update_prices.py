#!/usr/bin/env python3
"""
update_prices.py - refresh ESG Pulse Point prices from NSE's official MCP server.

Replaces the old scrape-a-third-party-site step. Source of record is now
NSE Bhavcopy (official end-of-day files), reached over the public MCP endpoint
at https://mcp.nseindia.in/bhavcopy/cm/mcp

Usage:
    python3 update_prices.py              # update data.json in place
    python3 update_prices.py --dry-run    # fetch, check, print, write nothing
    python3 update_prices.py --file X     # use a different feed file

Exit codes:
    0  data.json updated (or dry run passed all checks)
    1  a sanity check failed, nothing written
    2  could not reach NSE / bad response

Standard library only. No pip install, no MCP client needed.
"""

import argparse
import http.client
import json
import sys
import urllib.error
import urllib.request
from datetime import timedelta, timezone

BHAVCOPY = "https://mcp.nseindia.in/bhavcopy/cm/mcp"
IST = timezone(timedelta(hours=5, minutes=30))
BATCH = 50          # get_bulk_quote hard limit
MAX_MOVE = 25.0     # reject a day where any stock moved more than this %
TIMEOUT = 90


# ---------------------------------------------------------------- MCP plumbing

class Mcp:
    """Minimal JSON-RPC client for a streamable-HTTP MCP server."""

    def __init__(self, url):
        self.url = url
        self.session = None
        self._id = 0
        self._handshake()

    def _post(self, payload):
        body = json.dumps(payload).encode()
        headers = {
            "Content-Type": "application/json",
            "Accept": "application/json, text/event-stream",
        }
        if self.session:
            headers["Mcp-Session-Id"] = self.session
        req = urllib.request.Request(self.url, data=body, headers=headers)
        with urllib.request.urlopen(req, timeout=TIMEOUT) as r:
            sid = r.headers.get("Mcp-Session-Id")
            if sid:
                self.session = sid
            raw = r.read().decode()
        # server may answer as SSE even when we asked for json
        if raw.lstrip().startswith("event:") or raw.lstrip().startswith("data:"):
            for line in raw.splitlines():
                if line.startswith("data:"):
                    raw = line[5:].strip()
                    break
        return json.loads(raw)

    def _handshake(self):
        self._id += 1
        self._post({
            "jsonrpc": "2.0", "id": self._id, "method": "initialize",
            "params": {
                "protocolVersion": "2024-11-05",
                "capabilities": {},
                "clientInfo": {"name": "esg-pulse-point", "version": "1.0"},
            },
        })

    def call(self, tool, args):
        self._id += 1
        res = self._post({
            "jsonrpc": "2.0", "id": self._id, "method": "tools/call",
            "params": {"name": tool, "arguments": args},
        })
        if "error" in res:
            raise RuntimeError(f"{tool}: {res['error']}")
        content = res.get("result", {}).get("content") or []
        if not content:
            raise RuntimeError(f"{tool}: empty response")
        return json.loads(content[0]["text"])


# ---------------------------------------------------------------- the fetching

def usable(q):
    """NSE answers for an unknown symbol with a stub that has no date or close,
    so a quote only counts if it carries both."""
    return isinstance(q, dict) and q.get("date") and q.get("close") is not None


def fetch_quotes(mcp, symbols):
    """All symbols, in batches. Returns {SYM: quote} of usable quotes only."""
    out = {}
    for i in range(0, len(symbols), BATCH):
        chunk = symbols[i:i + BATCH]
        got = mcp.call("get_bulk_quote", {"symbols": chunk})
        kept = 0
        for q in got.get("quotes", []):
            if usable(q) and q.get("symbol"):
                out[q["symbol"]] = q
                kept += 1
        print(f"  batch {i // BATCH + 1}: asked {len(chunk)}, usable {kept}")
    return out


def fetch_index(mcp, name="Nifty 50"):
    snap = mcp.call("get_index_snapshot", {"date": "today", "filter": name})
    for ix in snap.get("indices", []):
        if ix["indexName"].strip().lower() == name.lower():
            return ix
    raise RuntimeError(f"index {name!r} not in snapshot")


def repair(mcp, quotes, old_items):
    """Fix the quotes that are odd for a known reason, and hold the rest.

    Two known causes. NSE sometimes returns a block-deal row (series BL) whose
    previous close is months old; the last ordinary row is the right one. And on
    the ex-date of a bonus or split the previous close is unadjusted, so it is
    multiplied by the factor NSE publishes. Anything still beyond MAX_MOVE keeps
    its last good price for the day, so one share can never block the others.
    Returns the symbols held."""
    held = []
    for s, q in quotes.items():
        pc = q.get("pct_change")
        if q.get("series") in (None, "EQ", "BE", "BZ") and (pc is None or abs(pc) <= MAX_MOVE):
            continue
        why = "no known reason"
        try:
            h = mcp.call("get_stock_history", {"symbol": s, "months": 1, "endDate": "today"})
            rows = [r for r in h.get("data", []) if r.get("series") in ("EQ", "BE", "BZ")]
            if rows:
                r = rows[-1]
                close, prev = r["close"], r["prevClose"]
                ca = mcp.call("get_corporate_actions",
                              {"symbol": s, "fromDate": r["date"], "toDate": r["date"]})
                for a in ca.get("actions", []):
                    f = a.get("adjustmentFactor") or 1
                    if a.get("exDate") == r["date"] and f != 1:
                        prev = round(prev * f, 2)
                        why = a.get("purpose")
                new = (close / prev - 1) * 100 if prev else 999
                if close > 0 and abs(new) <= MAX_MOVE:
                    if r["date"] == q["date"] or r["date"] >= max(x["date"] for x in rows):
                        q.update(close=close, prev_close=prev, pct_change=new)
                        print(f"  repaired {s}: {pc}% -> {new:.2f}% "
                              f"({why if why != 'no known reason' else 'used the last ordinary trade row, ' + r['date']})")
                        continue
        except Exception as e:                      # noqa: BLE001
            why = f"{type(e).__name__}: {e}"
        old = old_items.get(s)
        if old and old.get("p"):
            q.update(close=old["p"], prev_close=old["prev"], pct_change=old["chg"])
            held.append(s)
            print(f"  held {s} at its last good price: {pc}% move not explained ({why})")
    return held


# ------------------------------------------------------------------- the checks

def check(quotes, index, symbols, old_date):
    """Returns a list of problems. Empty list means the data is safe to write."""
    bad = []

    missing = [s for s in symbols if s not in quotes]
    if len(missing) > max(5, 0.02 * len(symbols)):
        bad.append(f"no usable quote for {len(missing)} symbol(s) "
                   f"(delisted, renamed, or typo?): {', '.join(missing[:8])}")

    # Across a thousand symbols a handful will have stopped trading (delisted,
    # merged, renamed), so their last Bhavcopy entry is old. Take the newest date
    # as the trading day and tolerate a few stragglers rather than refusing the
    # whole update; refuse only if a large share are behind, which would mean the
    # feed itself is stale rather than a few names being dead.
    dates = {q["date"] for q in quotes.values()}
    day = sorted(dates)[-1] if dates else None
    behind = [s for s, q in quotes.items() if q["date"] != day]
    if quotes and len(behind) > max(5, 0.02 * len(quotes)):
        bad.append(f"{len(behind)} of {len(quotes)} symbols are not on {day}: "
                   f"{', '.join(sorted(behind)[:8])}")
    elif behind:
        print(f"  note: {len(behind)} symbol(s) last traded before {day}, "
              f"kept at their last close: {', '.join(sorted(behind))}")

    if day and index.get("date") and index["date"] != day:
        bad.append(f"index date {index['date']} != quote date {day}")

    # never move the feed backwards in time
    if day and old_date and day < old_date[:10]:
        bad.append(f"NSE day {day} is older than the feed's {old_date[:10]}")

    for s, q in quotes.items():
        if not q.get("close") or q["close"] <= 0:
            bad.append(f"{s}: close is {q.get('close')}")
        pc = q.get("pct_change")
        if pc is not None and abs(pc) > MAX_MOVE:
            bad.append(f"{s}: {pc}% move looks wrong")

    if not index.get("close"):
        bad.append("index close missing")

    return bad, day


# -------------------------------------------------------------------- the write

def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--file", default="data.json")
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--print-market", action="store_true",
                    help="also print the market document on its own, to hand "
                         "to the artifact's db_write at path market/prices")
    args = ap.parse_args()

    with open(args.file) as f:
        feed = json.load(f)

    market = feed["market"]
    symbols = sorted(market["items"].keys())
    old_date = market.get("asof", "")
    print(f"feed has {len(symbols)} symbols, asof {old_date}")

    print(f"fetching from NSE Bhavcopy ({BHAVCOPY})")
    try:
        mcp = Mcp(BHAVCOPY)
        quotes = fetch_quotes(mcp, symbols)
        index = fetch_index(mcp)
        held = repair(mcp, quotes, market["items"])
    except (OSError, http.client.HTTPException, RuntimeError,
            ValueError, KeyError) as e:
        # OSError covers URLError, ConnectionResetError and RemoteDisconnected
        print(f"FAILED to reach NSE: {type(e).__name__}: {e}", file=sys.stderr)
        print("nothing written", file=sys.stderr)
        return 2

    print(f"got {len(quotes)} quotes, index {index['indexName']} "
          f"{index['close']} ({index['pctChange']:+}%) on {index['date']}")

    problems, day = check(quotes, index, symbols, old_date)
    if len(held) > max(3, 0.01 * len(symbols)):
        problems.append(f"{len(held)} shares moved more than {MAX_MOVE}% with no "
                        f"explanation, which suggests the feed itself is wrong")
    if problems:
        print("\nSANITY CHECKS FAILED, nothing written:", file=sys.stderr)
        for p in problems:
            print(f"  - {p}", file=sys.stderr)
        return 1
    print("sanity checks passed")

    if day == (old_date or "")[:10]:
        print(f"feed is already on {day}; refreshing values anyway")

    # NSE gives the close as of 15:30 IST on the trading day
    asof = f"{day}T15:30:00+05:30"
    moved = 0
    for s in symbols:
        if s not in quotes:                     # delisted or renamed: keep the last price
            print(f"  note: no quote for {s}; kept its last price")
            continue
        q = quotes[s]
        new = {"chg": round(q["pct_change"], 2),
               "p": q["close"],
               "prev": q["prev_close"]}
        if market["items"][s] != new:
            moved += 1
        market["items"][s] = new

    market["index"] = {"chg": round(index["pctChange"], 2), "v": index["close"]}
    market["asof"] = asof
    market["source"] = "NSE Bhavcopy (official, via NSE MCP)"
    feed["asof"] = asof

    print(f"{moved} of {len(symbols)} symbols changed value")

    if args.dry_run:
        print("--dry-run: not writing")
        return 0

    with open(args.file, "w") as f:
        json.dump(feed, f, separators=(",", ":"))
        f.write("\n")
    print(f"wrote {args.file} (asof {asof}, events untouched: {len(feed['events'])})")

    if args.print_market:
        with open("market.json", "w") as f:
            json.dump(market, f, separators=(",", ":"))
        print("wrote market.json (same content) for the artifact write")
        print("----- BEGIN market/prices -----")
        print(json.dumps(market, separators=(",", ":")))
        print("----- END market/prices -----")
    return 0


if __name__ == "__main__":
    sys.exit(main())

# Architecture

## The one idea holding it together

Every part of this project agrees on a single row shape:

```
(name, reference_close_D, reference_close_W, reference_close_M, LTP)
```

Percent change is always `LTP / reference_close - 1`, and the active timeframe just
selects *which* reference close to divide by. That is the entire model.

## Request flow

The browser loads the performance board at `/` or the Relative Rotation Graph at
`/rrg`. Both pages fetch JSON from the same loopback server. Python handles the
upstream requests to NSE and Yahoo Finance.

1. The board requests `/api/sectors.json` and renders the sector grid.
2. It requests `/api/constituents.json` and `/api/sparks.json` in parallel. It merges
   sparkline series by sector or symbol whenever either response arrives.
3. The rotation page requests `/api/rrg.json` for the selected scope and benchmark.
   It refreshes every two minutes while visible.

`store.py` keeps the results in memory. Board refreshes can receive a cached response
while the server rebuilds it. Expired RRG entries are rebuilt before the response.
See [HTTP routes](app.md#http-routes) for the freshness windows.

## Data sources and fallback

NSE supplies sector levels and reference closes, plus live stock membership, last
prices, previous closes and 30-day changes. Yahoo supplies weekly stock references,
sparklines and RRG history. If a stock's weekly reference is missing, the board
payload substitutes its daily reference and increments `weekly_missing`.

If NSE supplies no sector rows, the server uses Yahoo index history for sector
returns and flags the monthly reference as approximate. If NSE supplies no stock
rows, the server uses Yahoo stock data with the membership snapshot in `universe.py`.
A partial NSE response can leave some sectors or stocks missing.

The [split route payloads](data-model.md#board-api-payloads) carry source and fallback
information. Both HTML pages are served by `app.py`.

## What changed from the original design

The project began as a Fyers broker integration that polled on a timer, kept its own
`close_history.json`, and wrote into both an Excel workbook and a JSON file served by
a second process. That required a daily interactive login and a stored plaintext token,
and could not quote 9 of 11 sector indices — so it approximated them.

The current design removes the broker entirely. NSE supplies official complete figures
for every sector with no credentials, which eliminated the token, the login, the
self-built history file, the approximation, and two of the three processes.

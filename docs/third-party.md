# Third-Party Connections & Dependencies

Every external touchpoint. Short version: **two free key-less data sources, one CDN for
fonts, zero Python packages beyond the standard library.**

## 1. NSE — sector indices and constituents (primary)

| Item | Detail |
|---|---|
| Endpoint | `https://www.nseindia.com/api/allIndices` |
| Auth | **None** — no key, no account, no login |
| Used by | `app.py` → `fetch_nse_sectors()` |
| Calls per refresh | 13 (1 cookie prime + 1 allIndices + 11 constituent calls) |
| Returns | 139 indices; the 11 sectoral ones are selected by name |

Per index `allIndices` supplies `last`, `previousClose`, `oneWeekAgoVal` and
`oneMonthAgoVal` — official values for all three timeframes, which is why the current
design needs no historical endpoint and no locally-accumulated price history.

A second endpoint supplies constituents:

| Item | Detail |
|---|---|
| Endpoint | `/api/NextApi/apiClient/marketWatchApi?functionName=getIndicesData&symbol=<INDEX>` |
| Used by | `app.py` → `fetch_nse_constituents()` |
| Returns | NSE's **live index membership** plus `lastPrice`, `previousClose`, `perChange30d` per stock |

This is what makes membership authoritative rather than a hand-maintained list. Note the
two endpoints use **different index names** — `allIndices` says "NIFTY FINANCIAL
SERVICES", `marketWatchApi` wants "NIFTY FIN SERVICE".

**Access requirements.** NSE rejects plain scripted clients. It works only with full
browser-style headers (a real `User-Agent`, `sec-ch-ua`, `Sec-Fetch-*`) **and** a
session cookie obtained by requesting the homepage first. This is the most fragile
dependency in the project — hence the Yahoo fallback.

**Terms.** NSE publishes this data for its own site. There is no documented public API
contract, so treat it as best-effort. NSE licenses real-time redistribution through
authorised vendors (TrueData, Global Datafeeds); this is a personal-dashboard use, not
a redistribution one.

## 2. Yahoo Finance

Yahoo provides weekly stock references, intraday sparklines, RRG history and
fallback prices. The server uses Yahoo's Spark and Chart endpoints without an API
key. When a weekly stock reference is missing, the constituents response counts it
in `weekly_missing` and uses the previous daily close for that row.

## 3. Google Fonts — CDN

| Item | Detail |
|---|---|
| Host | `fonts.googleapis.com` (+ `fonts.gstatic.com`) |
| Used by | `Sector_Performance_Board.html` |
| Families | Barlow Condensed, Inter, JetBrains Mono |
| Required? | **No** — the page falls back to system fonts |

The only outbound request the browser itself makes. Remove the two `<link>` tags to go
fully offline.

## 4. Python packages

**None.** `app.py` and `universe.py` use only the standard library: `json`, `gzip`,
`datetime`, `urllib.parse`, `urllib.request`, `http.cookiejar`, `http.server`,
`socketserver`, `webbrowser`.

There is no `requirements.txt` because there is nothing to install. Verified on Python
3.12.10.

## 5. Localhost HTTP

| Item | Detail |
|---|---|
| Bind | Loopback on `127.0.0.1:8765` and `[::1]:8765` when IPv6 is available |
| Routes | [HTTP routes](app.md#http-routes) |
| CORS | None needed — page and data share an origin |
| Auth | None (nor needed; it is not externally reachable and holds no secrets) |

## Connections this project does NOT make

- No broker API. No trading, order, position or funds endpoints anywhere
- No credentials, tokens, API keys or secrets of any kind — nothing to leak or renew
- No database; no state is persisted at all between fetches
- No cloud services, external logging, error reporting, analytics or telemetry
- No package CDN in the HTML — no React, no charting library, no CSS framework
- No CI/CD, containers or deployment tooling

## Data provenance

The primary board uses NSE sector and stock figures, with Yahoo supplying weekly
stock references. Yahoo sector fallback uses index history and flags the monthly
reference as approximate. Stock fallback uses bundled membership and Yahoo prices.

## Removed dependency: Fyers

The project previously used the Fyers broker API via the `fyers-apiv3` package, needing
an app ID, a secret key and a browser login every trading day. It was removed because
NSE provides better data — official, complete for all 11 sectors — with no account at
all. The reasoning is in [live-data-options.md](live-data-options.md).

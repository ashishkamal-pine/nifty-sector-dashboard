# Data Model & File Formats

## The sector universe

**Membership is fetched live from NSE at runtime** — 11 sectors, 181 slots, 171 unique
symbols as of 2026-09-17. The `SECTORS` dict in `universe.py` is only the offline
fallback (refreshed from NSE on the same date); the XLSX `Constituents` sheet still
carries the original, now-outdated list.

| # | Sector | Count | NSE index name (primary) | Yahoo symbol (fallback) |
|---|---|---|---|---|
| 1 | Bank | 12 | NIFTY BANK | `^NSEBANK` |
| 2 | IT | 10 | NIFTY IT | `^CNXIT` |
| 3 | Auto | 12 | NIFTY AUTO | `^CNXAUTO` |
| 4 | Pharma | 12 | NIFTY PHARMA | `^CNXPHARMA` |
| 5 | FMCG | 11 | NIFTY FMCG | `^CNXFMCG` |
| 6 | Metal | 10 | NIFTY METAL | `^CNXMETAL` |
| 7 | Energy | 10 | NIFTY ENERGY | `^CNXENERGY` |
| 8 | Realty | 8 | NIFTY REALTY | `^CNXREALTY` |
| 9 | Media | 7 | NIFTY MEDIA | `^CNXMEDIA` |
| 10 | PSU Bank | 11 | NIFTY PSU BANK | `^CNXPSUBANK` |
| 11 | Fin Service | 16 | NIFTY FINANCIAL SERVICES | `^CNXFIN` ⚠️ |

⚠️ Yahoo's `^CNXFIN` is *NIFTY FINSRV25 50* — the narrower 25/50 variant. The primary
NSE path returns the real NIFTY Financial Services index, so this only matters in
fallback mode.

### Cross-sector duplicate stocks

Quoted once, emitted once per sector membership:

| Symbol | Sectors | Count |
|---|---|---|
| SBIN | Bank, PSU Bank, Fin Service | 3 |
| HDFCBANK | Bank, Fin Service | 2 |
| ICICIBANK | Bank, Fin Service | 2 |
| KOTAKBANK | Bank, Fin Service | 2 |
| AXISBANK | Bank, Fin Service | 2 |
| BANKBARODA | Bank, PSU Bank | 2 |
| PNB | Bank, PSU Bank | 2 |
| CANBK | Bank, PSU Bank | 2 |

Live values are therefore identical across sectors for these names.

### Symbol overrides

Three tickers no longer map 1:1 to a Yahoo listing (`SYMBOL_OVERRIDES` in `universe.py`):

| NSE ticker | Yahoo | Effect |
|---|---|---|
| `TATAMOTORS` | `TMCV` | remapped |
| `TV18BRDCST` | *(none)* | dropped — `NETWORK18` already covers Media |
| `LTIM` | *(none)* | dropped |

Net: **108 symbols fetched, 117 constituent rows** rather than 119.

## Symbol formats

| Kind | Format | Example |
|---|---|---|
| Equity (Yahoo) | `<SYMBOL>.NS` | `HDFCBANK.NS` |
| Index (Yahoo, fallback) | `^<INDEX>` | `^NSEBANK` |
| Index (NSE, primary) | full name | `NIFTY BANK` |
| Display / JSON | bare NSE symbol | `HDFCBANK` |

Built by `yahoo_stock()` in `universe.py`. The universe contains symbols with
punctuation — `M&M` and `BAJAJ-AUTO` — which are URL-encoded before use.

## The core row shape

Both row types share the same five fields:

| Field | Type | Meaning |
|---|---|---|
| `sector` | string | Sector name, matching the universe exactly |
| `indexSymbol` *(sector rows)* | string | Display label; gets `*` appended in fallback mode |
| `symbol` *(constituent rows)* | string | Bare NSE stock symbol |
| `prevD` | float | Reference close for **Daily** |
| `prevW` | float | Reference close for **Weekly** |
| `prevM` | float | Reference close for **Monthly** |
| `ltp` | float | Last traded price / current index level |

Percent change, everywhere: `(ltp - prev) / prev * 100`.

## Board API payloads

| Route | Fields |
|---|---|
| `/api/sectors.json` | `generated_at`, `source`, `note`, `reason`, `degraded`, `sectors`, `cache` |
| `/api/constituents.json` | `generated_at`, `weekly_missing`, `degraded`, `constituents`, `cache` |
| `/api/sparks.json` | `generated_at`, `covers`, `sectors`, `constituents`, `cache` |

Sector rows carry `sector`, `indexSymbol`, `approxWM`, `ltp`, `prevD`, `prevW`,
`prevM` and `tv`. Constituent rows carry `sector`, `symbol`, the same price fields and
`tv`. Sparkline responses map sector names and stock symbols to `{d, w, m}` series.
The browser merges those series into the corresponding rows. `cache` includes
`state` and `age` in seconds.

The compatibility route `/api/live_data.json` attaches `spark` to each row server-side.
Its `source_sectors` and `source_constituents` fields are hard-coded NSE labels. Read
`source` and `degraded` from the split routes to check actual provenance.

## Where the reference closes come from

**Sectors (primary, NSE `/api/allIndices`)** — one call supplies all three directly:

| Field | Source field |
|---|---|
| `ltp` | `last` |
| `prevD` | `previousClose` |
| `prevW` | `oneWeekAgoVal` |
| `prevM` | `oneMonthAgoVal` |

**Sectors (fallback, Yahoo)** use index history. The latest close supplies `ltp`.
The preceding observation supplies `prevD`, and weekly and monthly references use
the last close on or before seven days or one calendar month back. The monthly value
is flagged as approximate.

**Constituents (primary)** use NSE's last price and previous close, plus a monthly
reference reconstructed from NSE's 30-day change. Yahoo supplies the weekly close.
Missing weekly references use the daily close and are counted in `weekly_missing`.

**Constituents (fallback, Yahoo)** use bundled membership, one-day quote metadata for
the last price and previous close when available, and daily history for weekly and
monthly references.

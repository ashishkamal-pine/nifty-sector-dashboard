"""
app.py
------
The whole thing, in one command:

    python app.py

Opens http://localhost:8765 in your browser. Click "Load Data" and it fetches live
NSE prices right then and redraws the board.

WHAT IT NEEDS
  - Python 3.7+
  - Nothing else. No pip install, no API key, no login, no token, no Excel.

HOW IT WORKS
  This script is both the web server and the data fetcher. It serves the dashboard at
  "/" and exposes "/api/live_data.json". When the browser hits that endpoint, THIS
  script goes and fetches from Yahoo Finance and returns the result.

  That indirection is the entire point. Yahoo does not send CORS headers, so a browser
  cannot call it directly — but Python can, because Python is not a browser. And since
  the dashboard is served from the same origin as the API, the browser never has to
  make a cross-origin request at all.

DATA SOURCE
  Yahoo Finance's public chart/spark endpoints. No key, no account, no expiry.
  Unofficial and delayed — fine for a sector board, not for trading decisions.
  See docs/live-data-options.md.
"""

import json
import gzip
import time
import datetime as dt
import urllib.parse
import urllib.request
import concurrent.futures
import sys
import errno
import socket
import threading
import http.cookiejar
import http.server
import socketserver
import webbrowser

import smart_money
import market_map
import rrg
from store import Store
from universe import (SECTORS, YAHOO_INDEX, NSE_INDEX, NSE_CONSTITUENT_INDEX,
                      TRADINGVIEW_INDEX, ALL_STOCKS, yahoo_stock, tradingview_symbol)

PORT = 8765
HTML_FILE = "Sector_Performance_Board.html"
RRG_FILE = "RRG.html"
BENCHMARK = ("^NSEI", "NIFTY 50")     # RRG benchmark

STORE = Store(workers=4)

# How long each part stays fresh before a read triggers a background rebuild.
# Defined once: /api/<part>.json and the combined /api/live_data.json both read
# from the same keys, and it would be wrong for the same entry to be considered
# fresh for 45s down one route and 90s down another.
FRESH = {"sectors": 30, "constituents": 45, "sparks": 90, "rrg": 120}
# A payload built from the Yahoo fallback is not worth holding onto for as long
# as a healthy one: the interesting question is whether NSE is back, and the
# normal window would keep answering "still Yahoo" for 30-45s without asking.
DEGRADED_FRESH = 10
SPARK_URL = "https://query2.finance.yahoo.com/v7/finance/spark"
NSE_MCP_URL = "https://mcp.nseindia.in/cmmkt/mcp"
_MCP_CACHE = {}
_MCP_CACHE_LOCK = threading.Lock()
BATCH_SIZE = 20           # symbols per request; 30+ returns HTTP 400
RANGE = "3mo"             # enough bars to derive weekly and monthly references

# Sparkline series, one per timeframe. The range/interval pairs matter: the narrower
# sector indices have NO daily bars on Yahoo, but they do have intraday and hourly,
# which is why monthly uses 1h rather than 1d.
SPARK_RANGES = {"d": ("1d", "5m"), "w": ("5d", "15m"), "m": ("1mo", "1h")}
SPARK_POINTS = 32         # downsample target; enough shape for a 100px sparkline
TIMEOUT = 25
UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/125.0.0.0 Safari/537.36")   # both APIs reject bare clients

NSE_HOME = "https://www.nseindia.com/"
NSE_ALL_INDICES = "https://www.nseindia.com/api/allIndices"
NSE_CONSTITUENTS = ("https://www.nseindia.com/api/NextApi/apiClient/marketWatchApi"
                    "?functionName=getIndicesData&symbol=")


# ---------------------------------------------------------------------------
# Yahoo fetching
# ---------------------------------------------------------------------------
def _get_json(url):
    req = urllib.request.Request(url, headers={"User-Agent": UA, "Accept-Encoding": "gzip"})
    with urllib.request.urlopen(req, timeout=TIMEOUT) as r:
        raw = r.read()
    if r.headers.get("Content-Encoding") == "gzip":
        raw = gzip.decompress(raw)
    return json.loads(raw.decode("utf-8"))


def _chunked(seq, size):
    for i in range(0, len(seq), size):
        yield seq[i:i + size]


def fetch_bars(symbols, rng=RANGE):
    """
    Returns {yahoo_symbol: {"ltp": float, "prev_close": float|None,
                            "bars": [(date, close), ...] ascending}}.

    For stocks, one batched 3-month request returns the live price and ~65 daily bars,
    so daily / weekly / monthly all come from a single round trip.

    Note `prev_close` is only yesterday's close when rng == "1d"; over a longer range
    Yahoo reports the close at the START of that range instead.
    """
    out = {}
    for batch in _chunked(symbols, BATCH_SIZE):
        qs = urllib.parse.urlencode({"symbols": ",".join(batch), "range": rng, "interval": "1d"})
        data = None
        for attempt in range(3):                   # Yahoo 429s/502s are common and transient
            try:
                data = _get_json(f"{SPARK_URL}?{qs}")
                break
            except Exception as e:
                if attempt == 2:
                    print(f"  ! batch failed after 3 tries ({batch[0]}...): {e}")
                else:
                    time.sleep(1.5 * (attempt + 1))
        if data is None:
            continue
        for item in (data.get("spark", {}).get("result") or []):
            sym = item.get("symbol")
            try:
                resp = item["response"][0]
            except (KeyError, IndexError):
                continue
            meta = resp.get("meta", {})
            ts = resp.get("timestamp") or []
            closes = (resp.get("indicators", {}).get("quote") or [{}])[0].get("close") or []
            bars = [
                (dt.datetime.fromtimestamp(t, dt.timezone.utc).date(), float(c))
                for t, c in zip(ts, closes) if c is not None
            ]
            if not bars:
                continue
            ltp = meta.get("regularMarketPrice")
            pc = meta.get("chartPreviousClose")
            out[sym] = {
                "ltp": float(ltp) if ltp is not None else bars[-1][1],
                "prev_close": float(pc) if pc is not None else None,
                "bars": bars,
            }
    return out


# ---------------------------------------------------------------------------
# NSE (primary sector source)
#
# /api/allIndices returns, for every index in one call:
#     last, previousClose, oneWeekAgoVal, oneMonthAgoVal
# i.e. official daily / weekly / monthly reference levels with no approximation.
# NSE rejects plain scripted clients, so this needs full browser-ish headers and a
# cookie primed from the homepage first.
# ---------------------------------------------------------------------------
_NSE_BASE = {
    "User-Agent": UA,
    "Accept-Language": "en-GB,en-US;q=0.9,en;q=0.8",
    "Accept-Encoding": "gzip, deflate",
    "sec-ch-ua": '"Chromium";v="125", "Not.A/Brand";v="24"',
    "sec-ch-ua-mobile": "?0",
    "sec-ch-ua-platform": '"Windows"',
    "Connection": "keep-alive",
}
_NSE_NAV = dict(_NSE_BASE, **{
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Sec-Fetch-Dest": "document", "Sec-Fetch-Mode": "navigate",
    "Sec-Fetch-Site": "none", "Upgrade-Insecure-Requests": "1",
})
_NSE_API = dict(_NSE_BASE, **{
    "Accept": "*/*",
    "Referer": "https://www.nseindia.com/market-data/live-market-indices",
    "Sec-Fetch-Dest": "empty", "Sec-Fetch-Mode": "cors", "Sec-Fetch-Site": "same-origin",
})


def _nse_opener():
    cj = http.cookiejar.CookieJar()
    op = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(cj))
    req = urllib.request.Request(NSE_HOME, headers=_NSE_NAV)
    with op.open(req, timeout=TIMEOUT) as r:     # prime cookies
        r.read()
    return op


def fetch_institutional_activity():
    url = "https://www.nseindia.com/api/fiidiiTradeReact"
    request = urllib.request.Request(url, headers=_NSE_API)
    with _nse_opener().open(request, timeout=TIMEOUT) as response:
        body = response.read()
        if response.headers.get("Content-Encoding") == "gzip":
            body = gzip.decompress(body)
    rows = json.loads(body)
    if not isinstance(rows, list):
        raise ValueError("Unexpected NSE institutional activity response")
    return rows


def build_smart_money():
    return smart_money.build(fetch_institutional_activity)


def fetch_nse_sectors(op):
    """
    {sector: {"ltp","prevD","prevW","prevM","indexName"}} for every sector,
    or {} if NSE is unreachable. One HTTP call (plus one to prime cookies).
    """
    req = urllib.request.Request(NSE_ALL_INDICES, headers=_NSE_API)
    with op.open(req, timeout=TIMEOUT) as r:
        raw = r.read()
        if r.headers.get("Content-Encoding") == "gzip":
            raw = gzip.decompress(raw)
    rows = {i.get("index"): i for i in json.loads(raw).get("data", [])}

    out = {}
    for sector, name in NSE_INDEX.items():
        v = rows.get(name)
        if not v:
            continue
        ltp, p_d = v.get("last"), v.get("previousClose")
        p_w, p_m = v.get("oneWeekAgoVal"), v.get("oneMonthAgoVal")
        if not all(isinstance(x, (int, float)) and x for x in (ltp, p_d, p_w, p_m)):
            continue                              # incomplete -> let the fallback handle it
        out[sector] = {"ltp": float(ltp), "prevD": float(p_d),
                       "prevW": float(p_w), "prevM": float(p_m), "indexName": name}
    return out


def fetch_nse_constituents(op, index_name):
    """
    Authoritative live membership + prices for one sector index.

    Returns [{symbol, ltp, prevD, prevM}]. NSE gives previousClose (daily) and
    perChange30d (monthly) but carries NO weekly field for individual stocks, so
    prevM is reconstructed from the percentage and prevW is filled in from Yahoo
    afterwards.
    """
    url = NSE_CONSTITUENTS + urllib.parse.quote(index_name)
    req = urllib.request.Request(url, headers=dict(_NSE_API, **{
        "Referer": "https://www.nseindia.com/market-data/live-equity-market"}))
    with op.open(req, timeout=TIMEOUT) as r:
        raw = r.read()
        if r.headers.get("Content-Encoding") == "gzip":
            raw = gzip.decompress(raw)
    rows = json.loads(raw)["data"]["data"]

    out = []
    for r_ in rows:
        if not r_.get("series"):
            continue                       # the index's own row, not a constituent
        sym, ltp, p_d = r_.get("symbol"), r_.get("lastPrice"), r_.get("previousClose")
        if not sym or not isinstance(ltp, (int, float)) or not isinstance(p_d, (int, float)):
            continue
        pm = r_.get("perChange30d")
        prev_m = ltp / (1 + pm / 100) if isinstance(pm, (int, float)) and pm != -100 else p_d
        out.append({"symbol": sym, "ltp": float(ltp),
                    "prevD": float(p_d), "prevM": float(prev_m)})
    return out


def _spark_series(symbols, rng, iv):
    """{symbol: [close, ...]} for one range/interval. Close-only, gaps dropped."""
    qs = urllib.parse.urlencode({"symbols": ",".join(symbols), "range": rng, "interval": iv})
    out = {}
    for attempt in range(3):
        try:
            data = _get_json(f"{SPARK_URL}?{qs}")
            break
        except Exception:
            if attempt == 2:
                return out
            time.sleep(1.0 * (attempt + 1))
    for item in (data.get("spark", {}).get("result") or []):
        try:
            resp = item["response"][0]
        except (KeyError, IndexError):
            continue
        closes = (resp.get("indicators", {}).get("quote") or [{}])[0].get("close") or []
        vals = [float(c) for c in closes if c is not None]
        if len(vals) >= 2:
            out[item["symbol"]] = vals
    return out


def _downsample(vals, n=SPARK_POINTS):
    """Evenly thin a series to at most n points, always keeping the last one."""
    if len(vals) <= n:
        return [round(v, 2) for v in vals]
    step = (len(vals) - 1) / (n - 1)
    return [round(vals[int(round(i * step))], 2) for i in range(n)]


def fetch_sparks(symbols):
    """
    {symbol: {"d": [...], "w": [...], "m": [...]}} - one downsampled series per
    timeframe. Batched 20 symbols per request and threaded, so all three timeframes
    across ~180 symbols take about a second rather than thirty.
    """
    symbols = [s for s in symbols if s]
    jobs = [(key, chunk) for key in SPARK_RANGES for chunk in _chunked(symbols, BATCH_SIZE)]
    out = {}
    with concurrent.futures.ThreadPoolExecutor(max_workers=8) as ex:
        futs = {ex.submit(_spark_series, ch, *SPARK_RANGES[k]): k for k, ch in jobs}
        for fut in concurrent.futures.as_completed(futs):
            key = futs[fut]
            try:
                series = fut.result()
            except Exception:
                continue
            for sym, vals in series.items():
                out.setdefault(sym, {})[key] = _downsample(vals)
    return out


def references(bars):
    """
    Derive (prevD, prevW, prevM) from dated daily bars.

    Deliberately NOT using meta.chartPreviousClose: over a 3-month range that field is
    the close three months ago, not yesterday's.
    """
    last_date = bars[-1][0]

    def close_on_or_before(cutoff):
        for d, c in reversed(bars):
            if d <= cutoff:
                return c
        return None

    prev_d = close_on_or_before(last_date - dt.timedelta(days=1)) or bars[-1][1]
    prev_w = close_on_or_before(last_date - dt.timedelta(days=7)) or prev_d
    prev_m = close_on_or_before(last_date - dt.timedelta(days=30)) or prev_d
    return prev_d, prev_w, prev_m


def _mean(xs):
    return sum(xs) / len(xs) if xs else None


def _mean(xs):
    return sum(xs) / len(xs) if xs else None


def weekly_refs(symbols):
    """
    {symbol: prevW} from Yahoo. This is the ONE thing NSE does not provide for
    individual stocks, so Yahoo is used for nothing else at constituent level.
    """
    ymap = {}
    for sym in symbols:
        y = yahoo_stock(sym)
        if y:
            ymap.setdefault(y, sym)
    bars = fetch_bars(list(ymap))
    out = {}
    for ysym, data in bars.items():
        b = data["bars"]
        if not b:
            continue
        cutoff = b[-1][0] - dt.timedelta(days=7)
        for d, c in reversed(b):
            if d <= cutoff:
                out[ymap[ysym]] = c
                break
    return out


# ---------------------------------------------------------------------------
# Yahoo fallback
#
# NSE refuses some IP addresses outright. Measured across two machines, asking
# https://www.nseindia.com/ the same way: one address is served, the other gets 403
# for every client tried, curl.exe and its separate TLS stack included. There is
# nothing the code can do about that from the refused side.
#
# Yahoo is reachable from both, so when NSE cannot be reached the board falls back
# to Yahoo rather than showing an empty page. This is a DEGRADED mode and says so:
#
#   daily     accurate  - measured worst error vs official NSE, 0.15pp
#   weekly    accurate  - worst 0.24pp
#   monthly   APPROXIMATE - worst 2.16pp, because NSE's "one month ago" reference
#             date is its own and cannot be read while NSE is unreachable; this
#             uses the last close at least 30 days back instead
#   membership  from the offline snapshot in universe.py, not live NSE
#
# Index levels come from 2y of hourly bars resampled to daily closes, the same
# method rrg.py uses, because Yahoo carries real daily bars for only 3 of the 11
# sector indices but hourly bars for all of them.
# ---------------------------------------------------------------------------
def _same_date_last_month(last):
    """20 Sep -> 20 Aug; 31 Mar -> 28/29 Feb."""
    year, month = (last.year, last.month - 1) if last.month > 1 else (last.year - 1, 12)
    for day in range(last.day, 0, -1):
        try:
            return dt.date(year, month, day)
        except ValueError:
            continue
    return last - dt.timedelta(days=30)


def _refs_from_daily(day_map):
    """{date: close} -> (ltp, prevD, prevW, prevM) or None if too short."""
    days = sorted(day_map)
    if len(days) < 2:
        return None
    last = days[-1]
    ltp, prevD = day_map[last], day_map[days[-2]]

    def at_or_before(cut):
        for d in reversed(days):
            if d <= cut:
                return day_map[d]
        return None

    # "One month ago" is the same date a calendar month back, not a fixed 30 days.
    # Measured against NSE's own oneMonthAgoVal across the 11 sector indices: a flat
    # 30 days is worst 2.16pp out, the calendar month 1.43pp. Neither is exact,
    # because NSE's reference date is its own and cannot be read while NSE is down -
    # which is why the monthly figure is labelled approximate in this mode.
    return (ltp, prevD,
            at_or_before(last - dt.timedelta(days=7)) or prevD,
            at_or_before(_same_date_last_month(last)) or prevD)


def yahoo_sector_rows():
    """The 11 sector rows from Yahoo. Used only when NSE is unreachable."""
    closes = rrg.fetch_daily_closes(_get_json, [YAHOO_INDEX[s] for s in SECTORS])
    rows = []
    for sector in SECTORS:
        got = closes.get(YAHOO_INDEX[sector])
        if not got:
            continue
        refs = _refs_from_daily(got)
        if not refs:
            continue
        ltp, prevD, prevW, prevM = refs
        rows.append({
            "sector": sector, "indexSymbol": YAHOO_INDEX[sector],
            "approxWM": True,          # the monthly reference is ours, not NSE's
            "prevD": round(prevD, 2), "prevW": round(prevW, 2),
            "prevM": round(prevM, 2), "ltp": round(ltp, 2),
            "tv": TRADINGVIEW_INDEX.get(sector),
        })
    return rows


def mcp_sector_rows():
    """Overlay current official NSE index levels from the free MCP feed."""
    payload = nse_mcp_call("cm_get_live_indices", {"group": "all", "nameFilter": ""})
    items = [item for group in (payload.get("indices") or {}).values() for item in group]
    by_name = {item.get("indexName"): item for item in items}
    aliases = {"Bank": "NIFTY BANK", "IT": "NIFTY IT", "Auto": "NIFTY AUTO",
               "Pharma": "NIFTY PHARMA", "FMCG": "NIFTY FMCG", "Metal": "NIFTY METAL",
               "Energy": "NIFTY ENERGY", "Realty": "NIFTY REALTY", "Media": "NIFTY MEDIA",
               "PSU Bank": "NIFTY PSU BANK"}
    rows = []
    for sector, name in aliases.items():
        item = by_name.get(name)
        if not item:
            continue
        rows.append({"sector": sector, "indexSymbol": name, "approxWM": True,
                     "prevD": round(float(item["previousClose"]), 2),
                     "prevW": round(float(item["previousClose"]), 2),
                     "prevM": round(float(item["previousClose"]), 2),
                     "ltp": round(float(item["last"]), 2),
                     "tv": TRADINGVIEW_INDEX.get(sector)})
    return rows, payload.get("updatedAt")


def mcp_latest_stock_changes(symbols):
    """Small latest-price overlay for RRG constituent points."""
    def one(symbol):
        try:
            stock = nse_mcp_call("cm_get_stock_quote", {"symbol": symbol})["stock"]
            return symbol, float(stock["perChange"])
        except (OSError, ValueError, KeyError, TypeError):
            return symbol, None
    with concurrent.futures.ThreadPoolExecutor(max_workers=12) as pool:
        return {symbol: change for symbol, change in pool.map(one, symbols) if change is not None}


def yahoo_constituent_rows():
    """Offline membership + Yahoo prices. Used only when NSE is unreachable."""
    ymap = {}
    for sector, syms in SECTORS.items():
        for sym in syms:
            y = yahoo_stock(sym)
            if y:
                ymap[y] = (sector, sym)
    # Two ranges, because neither alone is right:
    #
    #   range=1d    meta.chartPreviousClose IS the previous close, and matches NSE's
    #               prevD exactly (median error 0.000pp across 171 stocks).
    #   range=3mo   enough history for the weekly and monthly references, but its
    #               daily bars have GAPS - 09-17 is missing for many stocks, so
    #               bars[-2] silently becomes the day before last rather than the
    #               previous close. That put 54 of 171 stocks out by more than
    #               0.5pp, worst 4.68pp, which is not worth shipping.
    live = fetch_bars(list(ymap), rng="1d")
    hist = fetch_bars(list(ymap), rng="3mo")
    rows = []
    for ysym, data in hist.items():
        sector, sym = ymap[ysym]
        refs = _refs_from_daily(dict(data["bars"]))
        if not refs:
            continue
        last_close, gap_prevD, prevW, prevM = refs
        today = live.get(ysym) or {}
        ltp = today.get("ltp") or data.get("ltp") or last_close
        prevD = today.get("prev_close") or gap_prevD
        rows.append({
            "sector": sector, "symbol": sym,
            "prevD": round(prevD, 2), "prevW": round(prevW, 2),
            "prevM": round(prevM, 2), "ltp": round(float(ltp), 2),
            "tv": tradingview_symbol(sym),
        })
    return rows


def mcp_constituent_rows():
    """Use MCP quotes for every bundled symbol, with Yahoo period references."""
    market = market_map_mcp_primary()
    if not market:
        return []
    refs = {row["symbol"]: row for row in yahoo_constituent_rows()}
    rows = []
    for row in market["rows"]:
        reference = refs.get(row["symbol"], {})
        for sector in row.get("sectors") or []:
            rows.append({"sector": sector, "symbol": row["symbol"],
                         "prevD": round(row["previous"], 2),
                         "prevW": round(reference.get("prevW") or row["previous"], 2),
                         "prevM": round(reference.get("prevM") or row["previous"], 2),
                         "ltp": round(row["price"], 2),
                         "tv": tradingview_symbol(row["symbol"]), "mcp": True})
    return rows


# ---------------------------------------------------------------------------
# Split builders
#
# Profiled on live data, the old single payload spent its time like this:
#     NSE cookie + allIndices   0.16s   <- all the sector grid needs
#     NSE constituents          2.15s   <- only the drilldown needs it
#     Yahoo weekly + sparks     2.56s   <- only the sparklines need it
# and shipped 171 KB when the grid itself is 2 KB. So the page waited five
# seconds for data it was not about to show. These build separately and the
# browser asks for them in the order it can use them.
# ---------------------------------------------------------------------------
def _why_unreachable(e):
    """A one-line plain-English cause for an NSE fetch failure."""
    t = f"{type(e).__name__}: {e}".lower()
    if "certificate" in t or "ssl" in t:
        return ("TLS certificate verification failed, which usually means antivirus or "
                "a company network is inspecting HTTPS traffic.")
    if "getaddrinfo" in t or "name or service" in t or "name resolution" in t:
        return ("the machine could not resolve nseindia.com - it is offline, or DNS is "
                "being filtered.")
    if "timed out" in t or "timeout" in t:
        return ("NSE accepted the connection but never replied - usually a firewall "
                "dropping traffic, or NSE rate-limiting this address.")
    if "403" in t or "401" in t:
        return ("NSE refused the request outright. It blocks addresses it judges "
                "automated, and measured across two machines that decision is per IP - "
                "on a refused address every client is refused, curl included, so there "
                "is nothing to change locally. The board falls back to Yahoo.")
    if "connection refused" in t or "unreachable" in t:
        return "the network refused the connection outright - typically a proxy or firewall."
    return f"{type(e).__name__}: {str(e)[:90]}"


def build_sectors():
    """The 11 official sector rows. ~0.2s, ~2 KB - this is what paints the grid."""
    started = dt.datetime.now()
    mcp_updated = None
    reason = None
    try:
        nse = fetch_nse_sectors(_nse_opener())
    except Exception as e:
        # Carry the real cause through to the page. "NSE unreachable" on its own sends
        # people hunting for a dashboard bug when the actual answer is a blocked
        # network, a TLS interception certificate, or NSE refusing that IP - and the
        # only place that said so was this console line, which nobody is looking at.
        reason = _why_unreachable(e)
        print(f"  ! NSE indices unreachable ({type(e).__name__}: {str(e)[:120]})")
        print(f"    {reason}  -  run 'python diagnose.py' for a full check")
        nse = {}
    sectors = []
    for sector in SECTORS:
        n = nse.get(sector)
        if not n:
            continue
        sectors.append({
            "sector": sector, "indexSymbol": n["indexName"], "approxWM": False,
            "prevD": round(n["prevD"], 2), "prevW": round(n["prevW"], 2),
            "prevM": round(n["prevM"], 2), "ltp": round(n["ltp"], 2),
            "tv": TRADINGVIEW_INDEX.get(sector),
        })

    degraded = False
    if not sectors:
        try:
            sectors = yahoo_sector_rows()
            degraded = bool(sectors)
            try:
                mcp_rows, mcp_updated = mcp_sector_rows()
                mcp_by_sector = {row["sector"]: row for row in mcp_rows}
                for row in sectors:
                    live = mcp_by_sector.get(row["sector"])
                    if live:
                        row.update({"prevD": live["prevD"], "ltp": live["ltp"],
                                    "indexSymbol": live["indexSymbol"], "mcp": True})
            except (OSError, ValueError, KeyError, TypeError):
                pass
            if degraded:
                print(f"  falling back to Yahoo for {len(sectors)} sector indices")
        except Exception as e:
            print(f"  ! Yahoo fallback failed too ({type(e).__name__}: {str(e)[:60]})")
    print(f"[{started:%H:%M:%S}] sectors: {len(sectors)}/{len(SECTORS)} "
          f"in {(dt.datetime.now()-started).total_seconds():.1f}s")
    if nse:
        source, note = "NSE (official indices)", "All sector figures are official NSE index values."
    elif degraded and any(row.get("mcp") for row in sectors):
        source = "NSE MCP + Yahoo history"
        note = ("Current sector levels come from NSE MCP. Yahoo supplies the historical "
                "references because the direct NSE web endpoint is unavailable. "
                "The MCP feed is delayed and the bundled sector list is used for coverage.")
    elif degraded:
        source = "Yahoo (NSE MCP unavailable)"
        note = ("Yahoo supplies the current and historical sector levels because the "
                "NSE MCP request was unavailable or rate-limited. MCP will be retried "
                "on the next refresh.")
    else:
        source = "NSE unreachable"
        note = (f"NSE unreachable - {reason} Yahoo could not fill in either. "
                f"Run 'python diagnose.py' in the project folder for a step-by-step check.")
    return {
        "generated_at": started.isoformat(timespec="seconds"),
        "source": source,
        "note": note,
        "reason": None if nse else reason,
        "degraded": degraded,
        "mcp_updated_at": mcp_updated,
        "sectors": sectors,
    }


def build_constituents():
    """Live NSE membership + prices, with Yahoo supplying the weekly reference."""
    started = dt.datetime.now()
    by_sector, weekly_missing = {}, 0
    try:
        op = _nse_opener()
        for sector, name in NSE_CONSTITUENT_INDEX.items():
            try:
                rows = fetch_nse_constituents(op, name)
                if rows:
                    by_sector[sector] = rows
            except Exception as e:
                print(f"  ! constituents failed for {sector} ({str(e)[:40]})")
    except Exception as e:
        print(f"  ! NSE unreachable for constituents ({str(e)[:50]})")

    constituents = []
    if by_sector:
        symbols = sorted({r["symbol"] for rows in by_sector.values() for r in rows})
        wk = weekly_refs(symbols)
        weekly_missing = len([x for x in symbols if x not in wk])
        for sector, rows in by_sector.items():
            for r in rows:
                constituents.append({
                    "sector": sector, "symbol": r["symbol"],
                    "prevD": round(r["prevD"], 2),
                    "prevW": round(wk.get(r["symbol"]) or r["prevD"], 2),
                    "prevM": round(r["prevM"], 2), "ltp": round(r["ltp"], 2),
                    "tv": tradingview_symbol(r["symbol"]),
                })
    degraded = False
    if not constituents:
        try:
            try:
                constituents = mcp_constituent_rows()
            except Exception:
                constituents = []
            if not constituents:
                constituents = yahoo_constituent_rows()
            degraded = bool(constituents)
            if degraded:
                print(f"  using NSE MCP quotes + Yahoo references "
                      f"for {len(constituents)} stocks")
        except Exception as e:
            print(f"  ! Yahoo constituent fallback failed ({type(e).__name__}: {str(e)[:60]})")

    print(f"[{started:%H:%M:%S}] constituents: {len(constituents)} rows "
          f"in {(dt.datetime.now()-started).total_seconds():.1f}s")

    # Sparklines are keyed by symbol and cached for twice as long as membership is,
    # so the two drift: a stock added by NSE showed no sparkline for up to the sparks
    # window, silently, because each cache expired on its own clock. If the symbol
    # set has moved, the sparks entry is dropped so the next read rebuilds it.
    _drop_sparks_if_membership_changed({c["symbol"] for c in constituents})
    return {
        "generated_at": started.isoformat(timespec="seconds"),
        "source": "NSE MCP + Yahoo references" if any(c.get("mcp") for c in constituents)
                  else ("Yahoo fallback" if degraded else "NSE"),
        "weekly_missing": weekly_missing,
        "degraded": degraded,
        "constituents": constituents,
    }


def _drop_sparks_if_membership_changed(symbols):
    spk = STORE.peek("sparks")[0]
    if not spk:
        return
    covered = set(spk.get("covers") or spk.get("constituents") or {})
    if covered and covered != symbols:
        added, gone = symbols - covered, covered - symbols
        print(f"  membership changed (+{len(added)} -{len(gone)}) - rebuilding sparklines"
              + (f" for {', '.join(sorted(added)[:4])}" if added else ""))
        STORE.drop("sparks")


def build_sparks(symbols=None):
    """Sparkline series keyed by sector name and by stock symbol."""
    started = dt.datetime.now()
    if symbols is None:
        # Depend on the constituents build rather than peeking at its cache. The
        # browser asks for constituents and sparks in parallel, so a peek can miss
        # and fall back to the static universe in universe.py - which is only
        # correct for as long as it happens to match NSE. Proven by pretending the
        # fallback was one symbol out of date: the cold build silently produced 170
        # sparklines instead of 171, with no error anywhere.
        #
        # When constituents is already cached, which is the normal case because the
        # warmer builds it first, this returns instantly and costs nothing.
        try:
            cons = STORE.get("constituents", build_constituents,
                             fresh=FRESH["constituents"])[0]
            symbols = sorted({c["symbol"] for c in cons.get("constituents", [])})
        except Exception as e:
            print(f"  ! sparks could not resolve membership ({str(e)[:40]}) - using fallback")
            symbols = list(ALL_STOCKS)
        symbols = symbols or list(ALL_STOCKS)
    want = {YAHOO_INDEX[s]: ("sector", s) for s in SECTORS}
    for sym in symbols:
        y = yahoo_stock(sym)
        if y:
            want[y] = ("stock", sym)
    series = fetch_sparks(list(want))
    out = {"sectors": {}, "constituents": {}}
    for ysym, (kind, name) in want.items():
        sp = series.get(ysym)
        if sp:
            out["sectors" if kind == "sector" else "constituents"][name] = sp
    print(f"[{started:%H:%M:%S}] sparklines: {len(out['sectors'])} sectors + "
          f"{len(out['constituents'])} stocks in "
          f"{(dt.datetime.now()-started).total_seconds():.1f}s")
    out["generated_at"] = started.isoformat(timespec="seconds")
    # Record exactly which stocks this build covers, so a later membership change
    # can be detected rather than silently leaving new rows without a sparkline.
    out["covers"] = sorted(out["constituents"])
    return out


def build_combined():
    """The original single payload, assembled from the parts (kept for /live_data.json)."""
    sec = STORE.get("sectors", build_sectors, fresh=FRESH["sectors"])[0]
    con = STORE.get("constituents", build_constituents, fresh=FRESH["constituents"])[0]
    spk = STORE.get("sparks", build_sparks, fresh=FRESH["sparks"])[0]
    sectors = [dict(s, spark=spk["sectors"].get(s["sector"], {})) for s in sec["sectors"]]
    constituents = [dict(c, spark=spk["constituents"].get(c["symbol"], {}))
                    for c in con["constituents"]]
    return {
        "generated_at": sec["generated_at"],
        "source": sec["source"] + " + Yahoo (weekly refs)",
        "source_sectors": "NSE allIndices (official)",
        "source_constituents": "NSE live membership",
        "note": sec["note"],
        "weekly_missing": con["weekly_missing"],
        "sectors": sectors,
        "constituents": constituents,
    }


def build_payload():
    """
    Sectors and constituents both come from NSE, which is authoritative for index
    levels AND for index membership. Yahoo is used for exactly one thing: the weekly
    reference price of individual stocks, which NSE does not publish.

    Falls back to the older Yahoo-index + hardcoded-universe path if NSE is blocked.
    """
    started = dt.datetime.now()
    print(f"[{started:%H:%M:%S}] fetching from NSE...")

    # ---- sectors: official daily / weekly / monthly in one call ----
    try:
        op = _nse_opener()
        nse = fetch_nse_sectors(op)
        print(f"  NSE indices: {len(nse)}/{len(SECTORS)} (official D/W/M)")
    except Exception as e:
        op, nse = None, {}
        print(f"  ! NSE indices unreachable ({str(e)[:60]})")

    # ---- constituents: live membership + daily/monthly, per sector ----
    by_sector, nse_const_ok = {}, 0
    if op is not None:
        for sector, name in NSE_CONSTITUENT_INDEX.items():
            try:
                rows = fetch_nse_constituents(op, name)
                if rows:
                    by_sector[sector] = rows
                    nse_const_ok += 1
            except Exception as e:
                print(f"  ! constituents failed for {sector} ({str(e)[:40]})")
        print(f"  NSE constituents: {nse_const_ok}/{len(NSE_CONSTITUENT_INDEX)} sectors, "
              f"{sum(len(v) for v in by_sector.values())} rows")

    # ---- Yahoo: weekly reference only ----
    constituents, approx, weekly_missing = [], [], 0
    if by_sector:
        symbols = sorted({r["symbol"] for rows in by_sector.values() for r in rows})
        wk = weekly_refs(symbols)
        missing = [x for x in symbols if x not in wk]
        print(f"  Yahoo weekly refs: {len(wk)}/{len(symbols)} symbols" +
              (f"  ! no weekly for {len(missing)}: {', '.join(missing[:6])}"
               f"{'...' if len(missing) > 6 else ''}" if missing else ""))
        weekly_missing = len(missing)
        for sector, rows in by_sector.items():
            for r in rows:
                p_w = wk.get(r["symbol"]) or r["prevD"]     # no weekly -> daily
                constituents.append({
                    "sector": sector, "symbol": r["symbol"],
                    "prevD": round(r["prevD"], 2), "prevW": round(p_w, 2),
                    "prevM": round(r["prevM"], 2), "ltp": round(r["ltp"], 2),
                })
    else:
        # fallback: hardcoded universe, all prices and history from Yahoo
        print("  ! falling back to the hardcoded universe + Yahoo prices")
        stock_syms = [y for y in (yahoo_stock(x) for x in ALL_STOCKS) if y]
        stocks = fetch_bars(stock_syms)
        print(f"  got {len(stocks)}/{len(stock_syms)} stocks from Yahoo")
        for sector, syms in SECTORS.items():
            for sym in syms:
                y = yahoo_stock(sym)
                q = stocks.get(y) if y else None
                if not q:
                    continue
                p_d, p_w, p_m = references(q["bars"])
                constituents.append({
                    "sector": sector, "symbol": sym,
                    "prevD": round(p_d, 2), "prevW": round(p_w, 2),
                    "prevM": round(p_m, 2), "ltp": round(q["ltp"], 2),
                })

    # ---- assemble sector rows ----
    pct = {}
    for c in constituents:
        for key, field in (("w", "prevW"), ("m", "prevM")):
            if c[field]:
                pct.setdefault(c["sector"], {}).setdefault(key, []).append(
                    (c["ltp"] - c[field]) / c[field] * 100)

    idx_hist = idx_today = {}
    if len(nse) < len(SECTORS):                    # only pay for Yahoo indices if needed
        index_syms = [YAHOO_INDEX[x] for x in SECTORS]
        idx_hist = fetch_bars(index_syms)
        idx_today = fetch_bars(index_syms, rng="1d")

    sectors = []
    for sector, ysym in YAHOO_INDEX.items():
        n = nse.get(sector)
        if n:
            sectors.append({
                "sector": sector, "indexSymbol": n["indexName"], "approxWM": False,
                "prevD": round(n["prevD"], 2), "prevW": round(n["prevW"], 2),
                "prevM": round(n["prevM"], 2), "ltp": round(n["ltp"], 2),
            })
            continue
        today = idx_today.get(ysym)
        if not today:
            print(f"  ! no index quote for {sector} ({ysym}) - sector omitted")
            continue
        ltp = today["ltp"]
        prev_d = today.get("prev_close") or ltp
        bars = (idx_hist.get(ysym) or {}).get("bars") or []
        if len(bars) > 5:
            _, prev_w, prev_m = references(bars)
            is_approx = False
        else:
            is_approx = True
            aw = _mean((pct.get(sector) or {}).get("w") or [])
            am = _mean((pct.get(sector) or {}).get("m") or [])
            prev_w = ltp / (1 + aw / 100) if aw not in (None, -100) else prev_d
            prev_m = ltp / (1 + am / 100) if am not in (None, -100) else prev_d
            approx.append(sector)
        sectors.append({
            "sector": sector, "indexSymbol": ysym.lstrip("^") + ("*" if is_approx else ""),
            "approxWM": is_approx,
            "prevD": round(prev_d, 2), "prevW": round(prev_w, 2),
            "prevM": round(prev_m, 2), "ltp": round(ltp, 2),
        })

    # ---- sparkline series for every row, one per timeframe ----
    want = [YAHOO_INDEX[r["sector"]] for r in sectors]
    want += [yahoo_stock(c["symbol"]) for c in constituents]
    sparks = fetch_sparks(sorted({w for w in want if w}))
    for r in sectors:
        r["spark"] = sparks.get(YAHOO_INDEX[r["sector"]], {})
        r["tv"] = TRADINGVIEW_INDEX.get(r["sector"])
    for c in constituents:
        c["spark"] = sparks.get(yahoo_stock(c["symbol"]) or "", {})
        c["tv"] = tradingview_symbol(c["symbol"])
    with_spark = sum(1 for x in sectors + constituents if x["spark"].get("d"))
    print(f"  sparklines: {with_spark}/{len(sectors) + len(constituents)} rows")

    elapsed = (dt.datetime.now() - started).total_seconds()
    print(f"  built {len(sectors)} sectors / {len(constituents)} constituents in {elapsed:.1f}s")
    if approx:
        print(f"  * weekly/monthly averaged from constituents for: {', '.join(approx)}")
    return {
        "generated_at": started.isoformat(timespec="seconds"),
        "source": (("NSE (official)" if nse else "Yahoo (fallback)") +
                   (" + Yahoo (weekly refs)" if by_sector else " + Yahoo (prices)")),
        "source_sectors": "NSE allIndices (official)" if nse else "Yahoo (fallback)",
        "source_constituents": ("NSE live membership" if by_sector
                                else "hardcoded universe + Yahoo"),
        "weekly_missing": weekly_missing,
        "note": (("All sector figures are official NSE index values."
                  if not approx else
                  "* = weekly/monthly derived from constituent average (no index history)") +
                 (f"  |  {weekly_missing} stock(s) have no weekly reference; "
                  "their weekly shows the daily change" if weekly_missing else "")),
        "sectors": sectors,
        "constituents": constituents,
    }


# ---------------------------------------------------------------------------
# RRG
# ---------------------------------------------------------------------------
def build_rrg(scope="sectors", name=None, timeframe="weekly", tail=rrg.DEFAULT_TAIL,
              bench="nifty"):
    """
    scope="sectors"  -> the 11 sector indices vs NIFTY 50
    scope="sector"   -> one sector's constituents, vs NIFTY 50 or vs their own index
    """
    timeframe = "daily" if timeframe == "daily" else "weekly"

    if scope == "sector" and name in SECTORS:
        # authoritative membership when NSE is reachable, hardcoded list otherwise
        syms = None
        try:
            rows = fetch_nse_constituents(_nse_opener(), NSE_CONSTITUENT_INDEX[name])
            syms = [r["symbol"] for r in rows] or None
        except Exception as e:
            print(f"  ! RRG: live membership failed for {name} ({str(e)[:40]}) - using fallback")
        syms = syms or SECTORS[name]
        members = [{"name": x, "symbol": yahoo_stock(x), "label": x,
                    "tv": tradingview_symbol(x)} for x in syms]
        members = [m for m in members if m["symbol"]]
        if bench == "sector":
            bench_sym, bench_label = YAHOO_INDEX[name], NSE_INDEX[name]
        else:
            bench_sym, bench_label = BENCHMARK
        title = name
    else:
        scope, name = "sectors", None
        members = [{"name": s_, "symbol": YAHOO_INDEX[s_], "label": NSE_INDEX[s_],
                    "tv": TRADINGVIEW_INDEX[s_]} for s_ in SECTORS]
        bench_sym, bench_label = BENCHMARK
        title = "NSE sectors"

    started = dt.datetime.now()
    print(f"[{started:%H:%M:%S}] RRG {scope}"
          f"{'/' + name if name else ''} {timeframe} vs {bench_label}...")
    out = rrg.build(_get_json, members, bench_sym, bench_label, timeframe, tail)
    mcp_updated = None
    if scope == "sector":
        latest = mcp_latest_stock_changes([m["name"] for m in members])
        for point in out.get("points", []):
            if point["name"] in latest:
                point["pct_change"] = latest[point["name"]]
        mcp_updated = dt.datetime.now(dt.timezone.utc).isoformat()
    else:
        try:
            _, mcp_updated = mcp_sector_rows()
        except (OSError, ValueError, KeyError, TypeError):
            cached_sectors, _ = STORE.peek("sectors")
            mcp_updated = cached_sectors.get("mcp_updated_at") if cached_sectors else None
    out["scope"] = scope
    out["sector"] = name
    out["title"] = title
    out["sectors"] = list(SECTORS)
    out["source"] = "Yahoo historical + NSE MCP latest" if mcp_updated else "Yahoo historical"
    out["mcp_updated_at"] = mcp_updated
    print(f"  {len(out['points'])} plotted, {len(out['skipped'])} skipped, "
          f"{(dt.datetime.now() - started).total_seconds():.1f}s")
    return out


# ---------------------------------------------------------------------------
# Server
# ---------------------------------------------------------------------------
def market_backfill(symbols, session):
    """Get timestamped five-minute closes for the NSE quote session."""
    mapped = {yahoo_stock(symbol): symbol for symbol in symbols if yahoo_stock(symbol)}

    def fetch(batch):
        query = urllib.parse.urlencode({"symbols": ",".join(batch), "range": "5d", "interval": "5m"})
        try:
            items = _get_json(f"{SPARK_URL}?{query}")["spark"]["result"]
            return {
                mapped[item["symbol"]]: [
                    (stamp, close) for stamp, close in zip(
                        response.get("timestamp") or [],
                        (response.get("indicators", {}).get("quote") or [{}])[0].get("close") or [],
                    )
                    if close is not None
                    and dt.datetime.fromtimestamp(stamp, market_map.IST).date() == session
                ]
                for item in items or [] if item.get("symbol") in mapped
                for response in item.get("response", [])[:1]
            }
        except (OSError, ValueError, KeyError, TypeError):
            return {}

    history = {}
    with concurrent.futures.ThreadPoolExecutor(max_workers=4) as pool:
        for batch in pool.map(fetch, _chunked(list(mapped), BATCH_SIZE)):
            history.update(batch)
    return history


def market_map_yahoo_fallback():
    """Build the Smart Money map from Yahoo's public Spark feed.

    NSE occasionally blocks server-side requests with a 403. Spark is the same
    delayed public market feed already used by the rest of this dashboard and
    exposes current OHLCV plus timestamps for the NSE symbols, so it is a safe
    degraded mode rather than an empty screen.
    """
    mcp_market = market_map_mcp_primary()
    if mcp_market:
        return mcp_market
    symbols = list(ALL_STOCKS)
    mapped = {yahoo_stock(symbol): symbol for symbol in symbols if yahoo_stock(symbol)}
    rows = []
    now = dt.datetime.now(market_map.IST)
    for batch in _chunked(list(mapped), BATCH_SIZE):
        query = urllib.parse.urlencode({"symbols": ",".join(batch), "range": "5d", "interval": "5m"})
        try:
            items = _get_json(f"{SPARK_URL}?{query}")["spark"]["result"] or []
        except (OSError, ValueError, KeyError, TypeError):
            continue
        for item in items:
            try:
                meta = (item.get("response") or [{}])[0].get("meta") or {}
                symbol = mapped[item["symbol"]]
                price = float(meta.get("regularMarketPrice"))
                previous = float(meta.get("previousClose") or meta.get("chartPreviousClose"))
                high = float(meta.get("regularMarketDayHigh") or price)
                low = float(meta.get("regularMarketDayLow") or price)
                opening = float(meta.get("regularMarketOpen") or previous)
                stamp = dt.datetime.fromtimestamp(int(meta.get("regularMarketTime")), market_map.IST)
                if not all(value > 0 for value in (price, previous, high, low, opening)):
                    continue
            except (KeyError, TypeError, ValueError, OSError, OverflowError):
                continue
            change = round(100 * (price / previous - 1), 3)
            move_range = max(high - low, price * 0.0025)
            sectors = [sector for sector, members in SECTORS.items() if symbol in members]
            history = []
            response = (item.get("response") or [{}])[0]
            for timestamp, close in zip(response.get("timestamp") or [],
                                        ((response.get("indicators") or {}).get("quote") or [{}])[0].get("close") or []):
                if close is not None:
                    history.append([int(timestamp), round(100 * (float(close) / previous - 1), 3)])
            if not history:
                history = [[int(stamp.timestamp()), change]]
            rows.append({"symbol": symbol, "price": price, "previous": previous,
                         "high": high, "low": low, "opening": opening,
                         "change": change,
                         "from_open": round(100 * (price / opening - 1), 3),
                         "sectors": sectors, "displacement": round((price - previous) / move_range, 3),
                         "history": history, "source": "Yahoo Finance", "delayed": True,
                         "stamp": stamp})
    if not rows:
        raise ValueError("Yahoo returned no Smart Money quotes")
    latest = max(row["stamp"] for row in rows)
    for row in rows:
        row.pop("stamp", None)
    # NSE's free MCP feed is authoritative for its live movers and indices. It
    # does not return the complete F&O universe or intraday history, so merge
    # the precise records it does provide over the Yahoo full-universe base.
    mcp_rows, mcp_indices, mcp_updated = nse_mcp_overlay()
    by_symbol = {row["symbol"]: row for row in rows}
    for quote in mcp_rows:
        row = by_symbol.get(quote["symbol"])
        if not row:
            continue
        for key in ("price", "previous", "high", "low", "opening", "change", "from_open"):
            if quote.get(key) is not None:
                row[key] = quote[key]
        row["source"] = "NSE MCP + Yahoo history"
        row["delayed"] = True
        row["mcp_updated_at"] = mcp_updated
    futures = []
    for symbol, yahoo in (("NIFTY", "^NSEI"), ("BANKNIFTY", "^NSEBANK"), ("SENSEX", "^BSESN")):
        try:
            query = urllib.parse.urlencode({"symbols": yahoo, "range": "5d", "interval": "5m"})
            item = (_get_json(f"{SPARK_URL}?{query}")["spark"]["result"] or [])[0]
            meta = (item.get("response") or [{}])[0].get("meta") or {}
            price = float(meta["regularMarketPrice"])
            previous = float(meta.get("previousClose") or meta["chartPreviousClose"])
            stamp = dt.datetime.fromtimestamp(int(meta["regularMarketTime"]), market_map.IST)
            futures.append({"symbol": symbol, "price": price,
                            "change": round(100 * (price / previous - 1), 2),
                            "expiry": "Index proxy", "source": "Yahoo Finance",
                            "as_of": stamp.isoformat(), "delayed": True})
        except (OSError, ValueError, KeyError, TypeError, IndexError, OverflowError):
            continue
    for symbol, index_name in (("NIFTY", "NIFTY 50"), ("BANKNIFTY", "NIFTY BANK")):
        quote = mcp_indices.get(index_name)
        if quote:
            futures = [item for item in futures if item["symbol"] != symbol]
            futures.append({"symbol": symbol, "price": quote["price"],
                            "change": quote["change"], "expiry": "Index proxy",
                            "source": "NSE MCP", "as_of": quote["as_of"],
                            "delayed": True})
    return {"as_of": latest.isoformat(), "rows": rows, "futures": futures,
            "backfilled": sum(len(row["history"]) > 1 for row in rows),
            "source": "NSE MCP + Yahoo Finance fallback", "delayed": True,
            "mcp_updated_at": mcp_updated}


def nse_mcp_call(name, arguments):
    cache_key = (name, json.dumps(arguments, sort_keys=True))
    now = time.monotonic()
    with _MCP_CACHE_LOCK:
        cached = _MCP_CACHE.get(cache_key)
        if cached and now - cached[0] < 30:
            return cached[1]
    payload = {"jsonrpc": "2.0", "id": 1, "method": "tools/call",
               "params": {"name": name, "arguments": arguments}}
    request = urllib.request.Request(
        NSE_MCP_URL, data=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json",
                 "Accept": "application/json, text/event-stream", "User-Agent": UA})
    with urllib.request.urlopen(request, timeout=12) as response:
        result = json.loads(response.read().decode("utf-8"))
    value = json.loads(result["result"]["content"][0]["text"])
    with _MCP_CACHE_LOCK:
        _MCP_CACHE[cache_key] = (time.monotonic(), value)
    return value


def market_map_mcp_primary():
    """Build the complete dashboard universe from NSE MCP stock quotes."""
    def quote(symbol):
        try:
            payload = nse_mcp_call("cm_get_stock_quote", {"symbol": symbol})
            stock = payload["stock"]
            price = float(stock["lastTradedPrice"])
            previous = float(stock["preClosePrice"])
            high = float(stock["highPrice"] or price)
            low = float(stock["lowPrice"] or price)
            opening = float(stock["openPrice"] or previous)
            stamp = dt.datetime.strptime(stock["latestTimestamp"], "%Y-%m-%d %H:%M:%S").replace(tzinfo=market_map.IST)
            if min(price, previous) <= 0:
                return None
            return symbol, dict(price=price, previous=previous, high=high, low=low,
                               opening=opening, change=round(100 * (price / previous - 1), 3),
                               from_open=round(100 * (price / opening - 1), 3), stamp=stamp,
                               source="NSE MCP", delayed=True,
                               volume=float(stock.get("volume") or 0),
                               turnover=float(stock.get("value") or 0))
        except (OSError, ValueError, KeyError, TypeError):
            return None

    with concurrent.futures.ThreadPoolExecutor(max_workers=20) as pool:
        results = [item for item in pool.map(quote, ALL_STOCKS) if item]
    if len(results) < max(80, len(ALL_STOCKS) * .55):
        return None
    session = max(row["stamp"] for _, row in results).date()
    symbols = [symbol for symbol, _ in results]
    try:
        history = market_backfill(symbols, session)
    except (OSError, ValueError, KeyError, TypeError):
        history = {}
    rows = []
    for symbol, row in results:
        previous = row["previous"]
        move_range = max(row["high"] - row["low"], row["price"] * .0025)
        points = history.get(symbol, [])
        row["history"] = [[int(stamp), round(100 * (float(close) / previous - 1), 3)]
                           for stamp, close in points]
        row["history"].append([int(row["stamp"].timestamp()), row["change"]])
        row["sectors"] = [sector for sector, members in SECTORS.items() if symbol in members]
        row["displacement"] = round((row["price"] - previous) / move_range, 3)
        row.pop("stamp", None)
        rows.append(dict(symbol=symbol, **row))
    latest = max((item["latestTimestamp"] for item in []), default=None)
    futures = []
    try:
        indices = nse_mcp_call("cm_get_live_indices", {"group": "derivatives", "nameFilter": ""})
        for symbol, name in (("NIFTY", "NIFTY 50"), ("BANKNIFTY", "NIFTY BANK")):
            item = next((x for x in indices["indices"]["derivatives"] if x["indexName"] == name), None)
            if item:
                stamp = dt.datetime.strptime(item["timeVal"], "%d-%b-%Y %H:%M").replace(tzinfo=market_map.IST)
                futures.append(dict(symbol=symbol, price=float(item["last"]),
                                    change=float(item["percChange"]), expiry="Index proxy",
                                    source="NSE MCP", as_of=stamp.isoformat(), delayed=True))
    except (OSError, ValueError, KeyError, TypeError, IndexError):
        pass
    try:
        query = urllib.parse.urlencode({"symbols": "^BSESN", "range": "5d", "interval": "5m"})
        meta = (_get_json(f"{SPARK_URL}?{query}")["spark"]["result"] or [])[0]["response"][0]["meta"]
        price = float(meta["regularMarketPrice"])
        previous = float(meta.get("previousClose") or meta["chartPreviousClose"])
        stamp = dt.datetime.fromtimestamp(int(meta["regularMarketTime"]), market_map.IST)
        futures.append(dict(symbol="SENSEX", price=price,
                            change=round(100 * (price / previous - 1), 2),
                            expiry="Index proxy", source="Yahoo Finance",
                            as_of=stamp.isoformat(), delayed=True))
    except (OSError, ValueError, KeyError, TypeError, IndexError, OverflowError):
        pass
    return {"as_of": max(row["as_of"] for row in futures) if futures else dt.datetime.now(market_map.IST).isoformat(),
            "rows": rows, "futures": futures, "backfilled": sum(len(row["history"]) > 1 for row in rows),
            "source": "NSE MCP", "delayed": True,
            "mcp_updated_at": dt.datetime.now(dt.timezone.utc).isoformat()}


def nse_mcp_overlay():
    """Read the free NSE Capital Market MCP server without credentials."""
    try:
        gainers = nse_mcp_call("cm_get_live_gainers", {})
        losers = nse_mcp_call("cm_get_live_losers", {})
        rows = {}
        for payload in (gainers, losers):
            for group in (payload.get("data") or {}).values():
                if not isinstance(group, dict):
                    continue
                for item in (group.get("data") or []):
                    symbol = item.get("symbol")
                    if symbol and symbol not in rows:
                        previous = float(item.get("prev_price") or 0)
                        price = float(item.get("ltp") or 0)
                        if price > 0 and previous > 0:
                            rows[symbol] = {"symbol": symbol, "price": price,
                                            "previous": previous,
                                            "high": float(item.get("high_price") or price),
                                            "low": float(item.get("low_price") or price),
                                            "opening": float(item.get("open_price") or previous),
                                            "change": round(float(item.get("perChange") or
                                                                   100 * (price / previous - 1)), 3),
                                            "from_open": round(100 * (price / float(item.get("open_price") or previous) - 1), 3)}
        indices = nse_mcp_call("cm_get_live_indices", {"group": "derivatives", "nameFilter": ""})
        index_rows = {}
        for item in (indices.get("indices") or {}).get("derivatives", []):
            index_rows[item["indexName"]] = {"price": float(item["last"]),
                                              "change": round(float(item["percChange"]), 2),
                                              "as_of": item.get("timeVal", "")}
        return list(rows.values()), index_rows, gainers.get("updatedAt") or indices.get("updatedAt")
    except (OSError, ValueError, KeyError, TypeError, IndexError):
        return [], {}, None


def market_structure(symbol, snapshot, interval="5m"):
    yahoo = yahoo_stock(symbol)
    url = "https://query2.finance.yahoo.com/v8/finance/chart/" + urllib.parse.quote(yahoo, safe="")
    ranges = {"1m": (1, "1d"), "5m": (5, "5d"), "15m": (15, "5d"),
              "60m": (60, "1mo"), "1d": (1440, "6mo")}
    minutes, period = ranges[interval]
    series = _get_json(url + "?" + urllib.parse.urlencode({"range": period, "interval": interval}))["chart"]["result"][0]
    quotes = series["indicators"]["quote"][0]
    candles = []
    for stamp, opening, high, low, close, volume in zip(
            series["timestamp"], quotes["open"], quotes["high"], quotes["low"],
            quotes["close"], quotes["volume"]):
        time = dt.datetime.fromtimestamp(stamp, market_map.IST)
        prices = (opening, high, low, close)
        if not all(value is not None for value in prices):
            continue
        if interval == "1d":
            end = time.replace(hour=15, minute=30, second=0)
        elif dt.time(9, 15) <= time.time() < dt.time(15, 30):
            end = min(time + dt.timedelta(minutes=minutes), time.replace(hour=15, minute=30, second=0))
        else:
            continue
        if end <= snapshot:
            candles.append((time, *prices, volume or 0))
    candles.sort()
    result = (market_map.candle_signals([bar[:5] for bar in candles], snapshot.date())
              if interval == "5m" else {})
    result.update(candles=[[time.isoformat(), *values] for time, *values in candles],
                  interval=interval, tv=tradingview_symbol(symbol))
    return result


class Handler(http.server.SimpleHTTPRequestHandler):
    def do_GET(self):
        path = urllib.parse.urlparse(self.path).path

        if path in ("/", "/index.html"):
            return self._send_file(HTML_FILE, "text/html; charset=utf-8")

        if path in ("/rrg", "/rrg.html"):
            return self._send_file(RRG_FILE, "text/html; charset=utf-8")

        if path == "/smart-money":
            return self._send_file("Smart_Money.html", "text/html; charset=utf-8")

        if path == "/api/market-structure.json":
            query = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
            symbol = query.get("symbol", [""])[0]
            market, _ = STORE.peek("market-map")
            if not market:
                market, _ = STORE.peek("market-map-yahoo")
            if not market or not any(row["symbol"] == symbol for row in market["rows"]):
                return self._send_json({"error": "Unknown market symbol"}, code=404)
            interval = query.get("interval", ["5m"])[0]
            if interval not in ("1m", "5m", "15m", "60m", "1d"):
                return self._send_json({"error": "Unsupported timeframe"}, code=400)
            snapshot = dt.datetime.fromisoformat(market["as_of"])
            bucket = int(snapshot.timestamp()) // 300
            try:
                value, _, _ = STORE.get(("market-structure", symbol, interval, bucket),
                                        lambda: market_structure(symbol, snapshot, interval), fresh=120)
            except (OSError, ValueError, KeyError, TypeError, IndexError):
                return self._send_json({"error": "Intraday candles unavailable"}, code=502)
            return self._send_json(value)

        if path == "/api/market-map.json":
            def build():
                opener = _nse_opener()

                def fetch(path):
                    request = urllib.request.Request("https://www.nseindia.com/api/" + path, headers=_NSE_API)
                    with opener.open(request, timeout=TIMEOUT) as response:
                        body = response.read()
                        if response.headers.get("Content-Encoding") == "gzip":
                            body = gzip.decompress(body)
                    return json.loads(body)

                def ranges(session):
                    key = ("market-map-ranges", session)
                    cached, _ = STORE.peek(key)
                    if cached is None:
                        STORE._refresh_async(key, lambda: market_map.daily_ranges(session))
                    return cached or {}

                def backfill(session, symbols):
                    key = ("market-map-backfill", session)
                    return STORE.get(key, lambda: market_backfill(symbols, session),
                                     fresh=300, max_stale=600)[0]

                return market_map.build(fetch, ranges, backfill, STORE)

            try:
                value, age, state = STORE.get("market-map", build, fresh=8, max_stale=8)
                return self._send_json(dict(value, cache={"age": round(age, 1), "state": state}))
            except (OSError, ValueError, KeyError, TypeError) as error:
                print("  ! direct NSE market map:", error, "· trying NSE MCP/Yahoo fallback")
                try:
                    value, age, state = STORE.get("market-map-yahoo", market_map_yahoo_fallback,
                                                  fresh=8, max_stale=60)
                    return self._send_json(dict(value, cache={"age": round(age, 1),
                                                               "state": state,
                                                               "fallback": True}))
                except (OSError, ValueError, KeyError, TypeError) as fallback_error:
                    print("  ! Yahoo Smart Money fallback:", fallback_error)
                    return self._send_json({"error": "Market quotes unavailable from NSE and Yahoo"}, code=502)

        if path == "/api/smart-money.json":
            query = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
            force = query.get("force") == ["1"]
            try:
                value, _, _ = STORE.get("smart-money", build_smart_money, fresh=300, force=force)
            except Exception as error:
                print("  ! smart money failed:", error)
                return self._send_json({"error": "Could not load NSE reports."}, code=502)
            return self._send_json(value)

        if path == "/api/rrg.json":
            q = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
            one = lambda k, d=None: (q.get(k) or [d])[0]
            key = (one("scope", "sectors"), one("name"), one("tf", "weekly"),
                   one("tail", str(rrg.DEFAULT_TAIL)), one("bench", "nifty"))
            force = one("force") in ("1", "true", "yes")
            try:
                make = lambda: build_rrg(scope=key[0], name=key[1], timeframe=key[2],
                                         tail=key[3], bench=key[4])
                # A rotation response must include the rebuilt positions, rather
                # than leaving the browser on a stale graph after a background build.
                payload, age, state = STORE.get(("rrg",) + key, make,
                                                fresh=FRESH["rrg"],
                                                max_stale=FRESH["rrg"], force=force)
                body = json.dumps(dict(payload, cache={"state": state,
                                                       "age": round(age, 1)})).encode()
            except Exception as e:
                print("  ! RRG failed:", e)
                return self._send_json({"error": str(e)}, code=502)
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)
            return

        # --- split, individually cached endpoints -------------------------
        # Freshness windows differ by how fast the underlying data moves and how
        # expensive it is: sector levels are cheap and move constantly, sparkline
        # series are expensive and barely change within a minute.
        PARTS = {
            "/api/sectors.json":      ("sectors",      build_sectors),
            "/api/constituents.json": ("constituents", build_constituents),
            "/api/sparks.json":       ("sparks",       build_sparks),
        }
        if path in PARTS:
            key, builder = PARTS[path]
            fresh = FRESH[key]
            cached = STORE.peek(key)[0]
            if cached and cached.get("degraded"):
                fresh = min(fresh, DEGRADED_FRESH)      # retry NSE sooner; see DEGRADED_FRESH
            q = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
            force = (q.get("force") or [""])[0] in ("1", "true", "yes")
            try:
                value, age, state = STORE.get(key, builder, fresh=fresh, force=force)
            except Exception as e:
                print(f"  ! {key} failed: {e}")
                return self._send_json({"error": str(e)}, code=502)
            return self._send_json(dict(value, cache={"state": state, "age": round(age, 1)}))

        if path == "/api/cache.json":                  # what is warm right now
            return self._send_json({"entries": STORE.stats()})

        if path in ("/api/live_data.json", "/live_data.json"):
            try:
                body = json.dumps(build_combined()).encode()
            except Exception as e:
                print("  ! fetch failed:", e)
                return self._send_json({"error": str(e)}, code=502)
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)
            return

        return self.send_error(404)

    def _send_file(self, name, ctype):
        try:
            with open(name, "rb") as f:
                body = f.read()
        except FileNotFoundError:
            return self.send_error(404, f"{name} not found next to app.py")
        self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def _send_json(self, obj, code=200):
        body = json.dumps(obj).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):
        pass    # the fetch itself already logs; keep the console readable


class Server(socketserver.ThreadingTCPServer):
    # Deliberately NOT allow_reuse_address: on Windows that lets a second instance
    # bind the same port, leaving a stale server answering with old code. Better to
    # fail loudly with "Address already in use".
    daemon_threads = True


class Server6(Server):
    """The same server on IPv6 loopback.

    "localhost" resolves to ::1 before 127.0.0.1 on Windows. Binding only the IPv4
    loopback does not make the IPv6 attempt fail fast - Windows drops the SYN rather
    than refusing it, so the client sits in a connect timeout before falling back.
    Measured on this machine: 2050 ms to connect to localhost:8765 against 0 ms to
    127.0.0.1:8765, on EVERY new connection. That dwarfed every other cost on the
    page. Listening on both loopbacks removes it whichever name is used.
    """
    address_family = socket.AF_INET6


if __name__ == "__main__":
    url = f"http://localhost:{PORT}/"

    # Bind BEFORE warming. Warming fires a full round of NSE and Yahoo requests on a
    # background thread, and a second instance that is about to die on "address already
    # in use" has no business making them.
    #
    # IPv6 loopback as well as IPv4; see Server6. Losing IPv6 is survivable - the v4
    # server still carries the dashboard - but a port that is already taken is not, and
    # the two must not be reported the same way. errno 10048/98 is EADDRINUSE.
    httpd6 = None
    try:
        httpd6 = Server6(("::1", PORT, 0, 0), Handler)
    except OSError as e:
        if e.errno in (errno.EADDRINUSE, 10048):
            sys.exit(f"Port {PORT} is already in use - app.py is most likely "
                     f"already running. Open {url} , or stop the other one first.")
        print(f"  (no IPv6 loopback: {e}; the dashboard is still at http://127.0.0.1:{PORT}/ )")

    try:
        httpd = Server(("127.0.0.1", PORT), Handler)
    except OSError as e:
        if httpd6:
            httpd6.server_close()
        if e.errno in (errno.EADDRINUSE, 10048):
            sys.exit(f"Port {PORT} is already in use - app.py is most likely "
                     f"already running. Open {url} , or stop the other one first.")
        raise

    if httpd6:
        threading.Thread(target=httpd6.serve_forever, daemon=True).start()

    # Build in the order the pages consume it, so the grid is ready first.
    STORE.warm([
        ("sectors",      build_sectors),
        ("constituents", build_constituents),
        ("sparks",       build_sparks),
        (("rrg", "sectors", None, "weekly", "12", "nifty"),
         lambda: build_rrg(scope="sectors", timeframe="weekly", tail="12")),
    ], label="warm")

    with httpd:
        print(f"Dashboard running at {url}")
        print('Click "Load Data" in the page to pull fresh prices. Ctrl+C to stop.\n')
        try:
            webbrowser.open(url)
        except Exception:
            pass
        try:
            httpd.serve_forever()
        except KeyboardInterrupt:
            print("\nStopped.")

"""NSE quote snapshots for the Smart Money market map."""
import datetime as dt
import math
import gzip
import json
import os
import re
import statistics
import threading
from collections import deque
from concurrent.futures import ThreadPoolExecutor
from urllib.parse import urlencode
from urllib.request import Request, urlopen

from smart_money import delivery_report
from universe import SECTORS

IST = dt.timezone(dt.timedelta(hours=5, minutes=30))
_lock = threading.Lock()
_history = {}
_session = None


def daily_ranges(session):
    days = [session - dt.timedelta(days=i) for i in range(1, 91)]
    reports = []
    with ThreadPoolExecutor(max_workers=8) as pool:
        for offset in range(0, len(days), 10):
            batch = [day for day in days[offset:offset + 10] if day.weekday() < 5]
            for future in [pool.submit(delivery_report, day) for day in batch]:
                try:
                    report = future.result()
                except (OSError, ValueError):
                    continue
                if report:
                    reports.append(report)
            if len(reports) >= 50:
                break
    samples = {}
    for report in reports[:50]:
        for symbol, row in report.items():
            samples.setdefault(symbol, []).append(row["range"])
    return {symbol: statistics.mean(values) for symbol, values in samples.items()
            if len(values) == 50 and sum(values) > 0}


def displacement(price, previous, high, low, average):
    move = price - previous
    if not move:
        return 0
    above = max(0, high - previous)
    below = max(0, previous - low)
    position = (price - low) / (high - low) if high > low else 0.5
    if move > 0:
        eligible = above >= 2 * below or (below > 0 and position >= 2 / 3)
    else:
        eligible = below >= 2 * above or (above > 0 and position <= 1 / 3)
    return round(move / average, 3) if eligible else 0


def upstox_contract(exchange, symbol, session):
    url = f"https://assets.upstox.com/market-quote/instruments/exchange/{exchange}.json.gz"
    with urlopen(url, timeout=8) as response:
        instruments = json.loads(gzip.decompress(response.read()))
    contracts = []
    for instrument in instruments:
        if (instrument.get("segment"), instrument.get("instrument_type"),
                instrument.get("underlying_symbol")) != (exchange + "_FO", "FUT", symbol):
            continue
        expiry = dt.datetime.fromtimestamp(instrument["expiry"] / 1000, IST).date()
        if expiry >= session:
            contracts.append((expiry, instrument["instrument_key"]))
    return min(contracts, default=None)


def upstox_futures(session, symbols, cache):
    token = os.getenv("UPSTOX_ACCESS_TOKEN")
    if not token or not symbols:
        return []
    contracts = {}
    for symbol in symbols:
        exchange = "BSE" if symbol == "SENSEX" else "NSE"
        try:
            contract = cache.get(("upstox-front", symbol, session),
                                 lambda: upstox_contract(exchange, symbol, session),
                                 fresh=3600)[0]
            if contract:
                expiry, instrument = contract
                contracts[instrument] = (symbol, expiry)
        except (OSError, ValueError, KeyError, TypeError):
            continue
    if not contracts:
        return []
    query = urlencode({"instrument_key": ",".join(contracts)})
    request = Request("https://api.upstox.com/v3/market-quote/quotes?" + query,
                      headers={"Authorization": "Bearer " + token, "Accept": "application/json"})
    try:
        with urlopen(request, timeout=8) as response:
            data = json.load(response)["data"]
    except (OSError, ValueError, KeyError, TypeError):
        return []

    futures = []
    for quote in data.values():
        try:
            symbol, expiry = contracts[quote["instrument_token"]]
            price = float(quote["last_price"])
            previous = float(quote["prev_close_price"])
            stamp = dt.datetime.fromtimestamp(int(quote["last_trade_time"]) / 1000, IST)
            if stamp.date() != session or min(price, previous) <= 0 or not all(map(math.isfinite, (price, previous))):
                continue
        except (KeyError, ValueError, TypeError, OSError, OverflowError):
            continue
        futures.append(dict(symbol=symbol, price=price, change=round(100 * (price / previous - 1), 2),
                            expiry=expiry.isoformat(), source="Upstox", as_of=stamp.isoformat()))
    return futures


def kotak_future(symbol, session):
    slug, segment = {"BANKNIFTY": ("nifty-bank-futures", "nse_fo"),
                     "SENSEX": ("bse-sensex-futures", "bse_fo")}[symbol]
    url = "https://www.kotakneo.com/futures-and-options/index-futures/" + slug + "/"
    with urlopen(url, timeout=8) as response:
        page = response.read().decode("utf-8")
    # The default page renders the near-month quote in its serialized page data.
    page = page.replace(r'\"', '"')
    match = re.search(r'"underlyingCompanyName":"' + symbol +
                      r'","heading":"[^"]+","headerPriceData":', page)
    if not match:
        return None
    decoder = json.JSONDecoder()
    quote, length = decoder.raw_decode(page[match.end():])
    contract_start = page.index('"contracts":', match.end() + length) + len('"contracts":')
    contracts, _ = decoder.raw_decode(page[contract_start:])
    expiry, contract = min(
        (dt.datetime.strptime(item["readableExpiryDate"], "%d-%b-%Y").date(), item["tradingSymbol"])
        for item in contracts if item.get("exchangeSegment") == segment
        and item.get("instrumentGroup") == "FUT" and item.get("symbol") == symbol
    )
    stamp = dt.datetime.strptime(quote["timestamp"], "As on %d %B, %Y | %I:%M %p IST").replace(tzinfo=IST)
    price = float(quote["price"].replace(",", ""))
    change = float(quote["percentage"].replace(",", ""))
    if stamp.date() != session or expiry < session or not math.isfinite(price) or price <= 0 or not math.isfinite(change):
        return None
    return dict(symbol=symbol, price=price, change=change, expiry=expiry.isoformat(),
                contract=contract, source="Kotak Neo", as_of=stamp.isoformat(), delayed=True)


def build(fetch, get_ranges, get_backfill, cache):
    global _session
    raw = fetch("NextApi/apiClient/marketWatchApi?functionName=getIndicesData&symbol=SECURITIES%20IN%20F%26O")
    rows = []
    for quote in raw["data"]["data"]:
        try:
            if quote["series"] != "EQ":
                continue
            stamp = dt.datetime.strptime(quote["lastUpdateTime"], "%d-%b-%Y %H:%M:%S").replace(tzinfo=IST)
            price, previous, high, low, opening = (
                float(quote[key]) for key in ("lastPrice", "previousClose", "dayHigh", "dayLow", "open"))
            if not all(math.isfinite(value) and value > 0 for value in (price, previous, high, low, opening)):
                continue
        except (KeyError, ValueError, TypeError):
            continue
        symbol = quote["symbol"]
        rows.append(dict(symbol=symbol, price=price, previous=previous, high=high, low=low,
                         opening=opening, stamp=stamp))
    if not rows:
        raise ValueError("NSE returned no F&O cash quotes")
    latest = max(row["stamp"] for row in rows)
    session = latest.date()
    ranges = get_ranges(session)
    backfill = get_backfill(session, [row["symbol"] for row in rows])
    with _lock:
        if _session != session:
            _history.clear()
            _session = session
        current = []
        for row in rows:
            stamp = row.pop("stamp")
            if stamp.date() != session:
                continue
            symbol = row["symbol"]
            price, previous = row["price"], row["previous"]
            row["change"] = round(100 * (price / previous - 1), 3)
            row["from_open"] = round(100 * (price / row["opening"] - 1), 3)
            row["sectors"] = [sector for sector, members in SECTORS.items() if symbol in members]
            row["displacement"] = (displacement(price, previous, row["high"], row["low"], ranges[symbol])
                                   if symbol in ranges else None)
            history = _history.setdefault(symbol, deque(maxlen=760))
            point = [int(stamp.timestamp()), row["change"]]
            if not history or point[0] > history[-1][0]:
                history.append(point)
            bars = {time: round(100 * (close / previous - 1), 3)
                    for time, close in backfill.get(symbol, []) if time < point[0]}
            bars.update(history)
            row["history"] = sorted(bars.items())
            current.append(row)

    futures = []
    for name, feed in (("NIFTY", "nse50_fut"), ("BANKNIFTY", "nsebank_fut")):
        try:
            contracts = fetch("liveEquity-derivatives?index=" + feed)["data"]
            contracts = [contract for contract in contracts if contract["underlying"] == name
                         and dt.datetime.strptime(contract["expiryDate"], "%d-%b-%Y").date() >= session]
            front = min(contracts, key=lambda contract: dt.datetime.strptime(contract["expiryDate"], "%d-%b-%Y"))
            futures.append(dict(symbol=name, price=front["lastPrice"], change=front["pChange"],
                                expiry=front["expiryDate"], source="NSE"))
        except (OSError, ValueError, KeyError, TypeError):
            continue
    available = {quote["symbol"] for quote in futures}
    futures.extend(upstox_futures(session, [symbol for symbol in ("NIFTY", "BANKNIFTY", "SENSEX")
                                          if symbol not in available], cache))
    available = {quote["symbol"] for quote in futures}
    for symbol in ("BANKNIFTY", "SENSEX"):
        if symbol in available:
            continue
        try:
            quote = cache.get(("kotak-future", symbol, session),
                              lambda: kotak_future(symbol, session), fresh=60, max_stale=180)[0]
            if quote:
                futures.append(quote)
        except (OSError, ValueError, KeyError, TypeError):
            continue
    return {"as_of": latest.isoformat(), "rows": current, "futures": futures,
            "backfilled": sum(bool(backfill.get(row["symbol"])) for row in current)}
def candle_signals(candles, session):
    """Calculate structure from completed five-minute candles in session order."""
    current = [bar for bar in candles if bar[0].date() == session]
    previous = [bar for bar in candles if bar[0].date() < session]
    prior_day = previous[-1][0].date() if previous else None
    prior = [bar for bar in previous if bar[0].date() == prior_day]
    levels = {}
    if prior:
        levels.update(PDH=max(bar[2] for bar in prior), PDL=min(bar[3] for bar in prior))
    opening = current[:3]
    if [bar[0].strftime("%H:%M") for bar in opening] == ["09:15", "09:20", "09:25"]:
        levels.update(ORH=max(bar[2] for bar in opening), ORL=min(bar[3] for bar in opening))
    swings = {}
    direction = None
    event = None
    events = []
    block = None
    gaps = []
    sweeps = {}
    for i, (stamp, opening_price, high, low, close) in enumerate(current):
        if i >= 6:
            middle = current[i - 3]
            neighbors = current[i - 6:i - 3] + current[i - 2:i + 1]
            if all(middle[2] > bar[2] for bar in neighbors):
                swings["up"] = (middle[2], i - 3)
            if all(middle[3] < bar[3] for bar in neighbors):
                swings["down"] = (middle[3], i - 3)
        if block and (close < block["low"] if block["direction"] == "up" else close > block["high"]):
            block = None
        for side in tuple(swings):
            level, swing_index = swings[side]
            if not (close > level if side == "up" else close < level):
                continue
            del swings[side]
            event = dict(kind="CHoCH" if direction and side != direction else "BOS",
                         direction=side, price=level, time=stamp.isoformat())
            events.append(event)
            direction = side
            baseline = statistics.mean(bar[2] - bar[3] for bar in current[:i])
            for bar in reversed(current[swing_index:i]):
                opposing = bar[4] < bar[1] if side == "up" else bar[4] > bar[1]
                if opposing and bar[2] - bar[3] < 2 * baseline:
                    block = dict(direction=side, low=bar[3], high=bar[2])
                    break
        gaps = [gap for gap in gaps if (low > gap["low"] if gap["direction"] == "up" else high < gap["high"])]
        if i >= 2 and stamp - current[i - 2][0] == dt.timedelta(minutes=10):
            first = current[i - 2]
            if low > first[2]:
                gaps.append(dict(direction="up", low=first[2], high=low))
            elif high < first[3]:
                gaps.append(dict(direction="down", low=high, high=first[3]))
        for name, level in levels.items():
            if name.startswith("OR") and i < 3:
                continue
            if (high > level > close if name.endswith("H") else low < level < close):
                sweeps[name] = stamp.isoformat()
    return dict(count=len(current), event=event, block=block, gap=gaps[-1] if gaps else None,
                sweeps=sweeps, levels=levels, events=events, as_of=current[-1][0].isoformat() if current else None)

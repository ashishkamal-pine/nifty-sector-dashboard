"""NSE institutional activity and end-of-day delivery statistics."""
import csv
import datetime as dt
from concurrent.futures import ThreadPoolExecutor
from urllib.error import HTTPError
from urllib.request import Request, urlopen

from universe import SECTORS, tradingview_symbol


def delivery_report(day):
    url = f"https://nsearchives.nseindia.com/products/content/sec_bhavdata_full_{day:%d%m%Y}.csv"
    try:
        with urlopen(Request(url, headers={"User-Agent": "Mozilla/5.0"}), timeout=8) as response:
            lines = response.read().decode("utf-8-sig").splitlines()
    except HTTPError as error:
        if error.code in (403, 404):
            return {}
        raise

    rows = {}
    for row in csv.DictReader(lines, skipinitialspace=True):
        if row.get("SERIES") != "EQ":
            continue
        try:
            volume = int(row["TTL_TRD_QNTY"])
            previous = float(row["PREV_CLOSE"])
            rows[row["SYMBOL"]] = {
                "close": float(row["CLOSE_PRICE"]),
                "change": round(100 * (float(row["CLOSE_PRICE"]) / previous - 1), 2),
                "volume": volume,
                "range": float(row["HIGH_PRICE"]) - float(row["LOW_PRICE"]),
                "delivery": float(row["DELIV_PER"]),
                "turnover": round(float(row["TURNOVER_LACS"]) / 100, 2),
            }
        except (KeyError, ValueError, ZeroDivisionError):
            continue
    return rows


def build(fetch_institutions):
    errors = {}
    try:
        institutions = fetch_institutions()
        if not institutions:
            errors["institutions"] = "NSE has not published institutional activity."
    except (OSError, ValueError):
        institutions = []
        errors["institutions"] = "Could not load institutional activity from NSE."

    today = dt.datetime.now(dt.timezone(dt.timedelta(hours=5, minutes=30))).date()
    days = [today - dt.timedelta(days=offset) for offset in range(14)]
    days = [day for day in days if day.weekday() < 5]
    reports = []
    with ThreadPoolExecutor(max_workers=5) as pool:
        for day, future in zip(days, [pool.submit(delivery_report, day) for day in days]):
            try:
                report = future.result()
            except (OSError, ValueError):
                continue
            if report:
                reports.append((day, report))

    rows = []
    if reports:
        latest, report = reports[0]
        history = reports[1:5]
        membership = {}
        for sector, symbols in SECTORS.items():
            for symbol in symbols:
                membership.setdefault(symbol, []).append(sector)
        for symbol, sectors in membership.items():
            if symbol not in report:
                continue
            row = report[symbol]
            volumes = [past[symbol]["volume"] for _, past in history if symbol in past]
            average = sum(volumes) / len(volumes) if volumes else 0
            rows.append(dict(row, symbol=symbol, sectors=sectors, tv=tradingview_symbol(symbol),
                             rvol=round(row["volume"] / average, 2) if average else None))
    else:
        latest = None
        errors["delivery"] = "Could not load NSE daily delivery reports."

    return {"session": latest.isoformat() if latest else None, "institutions": institutions,
            "sectors": list(SECTORS), "rows": rows, "errors": errors}

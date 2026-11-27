"""
NESO's open "Day-Ahead Power Exchange prices (Nord Pool)" dataset -- the N2EX GB day-ahead auction price, the
headline day-ahead price in GB Power Weekly (the Market Index Price stays on the weekly chart as a second line).

    https://www.neso.energy/data-portal/day-ahead-power-exchange-prices-nordpool
    CKAN resource 4f27eea5-7038-4f73-9740-e3e4ad47c26a, fields Date / Delivery Period ("17:00 - 18:00") / Price (GBP)

Two things that matter, both checked against the live data rather than assumed:
  * The delivery periods are UTC ("Delivery Period (GMT)" in NESO's own field metadata), not UK local time. A UK
    settlement day therefore starts at 23:00 UTC of the previous Date during BST. Every hour is mapped to
    settlement periods from its real UTC instant (settlement.utc_to_settlement), never from the label.
  * The price is hourly, so both half-hour settlement periods in an hour carry the same value (that IS the auction
    result: GB's day-ahead auction clears hourly).
The series is stored as 'n2ex_da' in `prices` (run='NA'); the Elexon Market Index series keeps its old name
'day_ahead' because the Live pages still read it.
"""

from __future__ import annotations

import time
from datetime import date, datetime, timedelta, timezone

import requests

from ..settlement import utc_to_settlement
from ..storage import NA_RUN, PriceRow

BASE = "https://api.neso.energy/api/3/action/datastore_search_sql"
RESOURCE_ID = "4f27eea5-7038-4f73-9740-e3e4ad47c26a"
SERIES = "n2ex_da"
# NESO's history starts at Date 2021-09-20; the first UK delivery day it covers completely is the 21st (it begins
# at 23:00 UTC on the 20th). Weeks starting before this fall back to the Market Index Price -- see metrics.py.
FIRST_COMPLETE_DAY = date(2021, 9, 21)
TIMEOUT = 60
RETRIES = 3
RETRY_BACKOFF_SECONDS = 3


def _fetch_records(start: date, end: date) -> list[dict]:
    # One UK day touches two UTC dates (and the hour that belongs to the next UK day sits on the last UTC date), so
    # ask for a day either side and let to_rows() keep only what lands inside [start, end].
    lo, hi = start - timedelta(days=1), end + timedelta(days=1)
    sql = (
        f'SELECT "Date", "Delivery Period", "Price" FROM "{RESOURCE_ID}" '
        f"WHERE \"Date\" >= '{lo.isoformat()}' AND \"Date\" <= '{hi.isoformat()}' "
        f'ORDER BY "_id" ASC LIMIT 32000'
    )
    last_error: Exception | None = None
    for attempt in range(RETRIES):
        try:
            resp = requests.get(BASE, params={"sql": sql}, timeout=TIMEOUT)
            resp.raise_for_status()
            body = resp.json()
            if not body.get("success"):
                raise RuntimeError(f"NESO API error: {body}")
            return body["result"]["records"]
        except (requests.RequestException, RuntimeError) as e:
            last_error = e
            if attempt < RETRIES - 1:
                time.sleep(RETRY_BACKOFF_SECONDS * (attempt + 1))
    raise last_error  # type: ignore[misc]


def to_rows(records: list[dict], start: date, end: date) -> list[PriceRow]:
    """Hourly UTC records -> half-hourly PriceRows for settlement days start..end. Pure function -- no network.
    A record with no price (NESO: "null if no price was set") is skipped, which leaves a gap the report discloses."""
    out: dict[tuple[date, int], float] = {}
    for r in records:
        price = r.get("Price")
        if price in (None, ""):
            continue
        hour = int(str(r["Delivery Period"]).split(":")[0])
        day = date.fromisoformat(str(r["Date"])[:10])
        first = datetime(day.year, day.month, day.day, hour, tzinfo=timezone.utc)
        for half in (0, 30):
            sd, sp = utc_to_settlement(first + timedelta(minutes=half))
            if start <= sd <= end:
                out[(sd, sp)] = float(price)
    return [PriceRow(series=SERIES, sd=sd, sp=sp, run=NA_RUN, value=v) for (sd, sp), v in sorted(out.items())]


def fetch_range(start: date, end: date) -> list[PriceRow]:
    return to_rows(_fetch_records(start, end), start, end)

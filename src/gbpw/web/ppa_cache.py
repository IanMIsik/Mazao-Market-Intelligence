"""
PPA Tools page data, computed once per refresh instead of once per view -- same idea and rules as bess_cache.py.

Why: the capture-price figures join ~180k wind and ~180k solar periods against IMRP (all-time window), and when the
database pages are not in the AWS instance's small OS cache the 12-month default took ~3.6 s and `?window=all`
16 s per visit. The page is backward-looking and changes slowly, so the result is kept until the next fetch lands.
The queries themselves also changed (ppa_metrics._monthly_sums): the database now adds the figures up instead of
shipping every joined period to Python, and the overall figure and the monthly chart share one pass.
"""

from __future__ import annotations

import logging
import sqlite3
import time
from datetime import date, timedelta
from pathlib import Path

from .. import desnz_metrics, ppa_metrics
from ..storage import connect, latest_fetch_ts
from .bess_cache import _db_identity
from .page_cache import PageCache

logger = logging.getLogger("gbpw.web.ppa_cache")

MAX_ENTRIES = 12

# Longer, calendar-shaped buckets suit a capture-rate view better than
# BESS Analytics' 7/30/90-day window -- capture price is normally
# discussed monthly/annually, not as a short trailing window. A safely-
# early anchor date stands in for "all-time" rather than querying for the
# real earliest date first; the range query below simply returns nothing
# for dates before whatever's actually been ingested.
EARLIEST_POSSIBLE = date(2000, 1, 1)
WINDOWS = {"ytd": "Year to date", "12m": "Last 12 months", "3y": "Last 3 years", "all": "All-time"}
DEFAULT_WINDOW = "12m"

_cache = PageCache(MAX_ENTRIES)


def _is_year(window: str) -> bool:
    return len(window) == 4 and window.isdigit()


def window_dates(window: str, today: date) -> tuple[date, date]:
    if _is_year(window):
        year = int(window)
        return date(year, 1, 1), min(date(year, 12, 31), today)
    if window == "ytd":
        return date(today.year, 1, 1), today
    if window == "3y":
        return today - timedelta(days=3 * 365), today
    if window == "all":
        return EARLIEST_POSSIBLE, today
    return today - timedelta(days=365), today  # "12m" and any unrecognized value


def resolve_window(db: sqlite3.Connection, window: str) -> str:
    """The window actually used: an unknown value falls back to the default, same as before."""
    valid = set(WINDOWS) | {str(y) for y in ppa_metrics.available_years(db)}
    return window if window in valid else DEFAULT_WINDOW


def build_page_data(db: sqlite3.Connection, window: str) -> dict:
    """Everything ppa_tools.html needs except `request` / `active_nav`. `window` must already be resolved."""
    years = ppa_metrics.available_years(db)
    today = date.today()
    start, end = window_dates(window, today)

    wind, wind_by_month = ppa_metrics.capture_price_and_by_month(db, "wind", start, end)
    solar, solar_by_month = ppa_metrics.capture_price_and_by_month(db, "solar", start, end)
    curtailment = ppa_metrics.curtailment_risk(db, start, end)

    return {
        "window": window,
        "windows": WINDOWS,
        "years": years,
        "start": start,
        "end": end,
        "wind": wind,
        "solar": solar,
        "curtailment": curtailment,
        "chart_data": ppa_metrics.capture_rate_chart_data(wind_by_month, solar_by_month),
        # CfD benchmark is window-independent (a fixed historical register of
        # completed auctions, not something the date-range picker filters) --
        # same treatment as the IMRP capture-price comparison already on this
        # page not being scoped to a "window" either.
        "cfd_wind": ppa_metrics.cfd_benchmark(db, "wind"),
        "cfd_solar": ppa_metrics.cfd_benchmark(db, "solar"),
        # Also window-independent (like the CfD benchmark above) -- a
        # 14-year outturn history + a 2050-year scenario band isn't
        # something the short-window picker above should filter.
        "long_term": desnz_metrics.long_term_outlook(db),
    }


def get_page_data(db: sqlite3.Connection, last_updated: str, window: str) -> tuple[dict, bool]:
    """(page data, served_from_cache). Resolves the window first so junk values share the default's entry."""
    window = resolve_window(db, window)
    if not last_updated:  # no freshness signal -> cannot know a cached copy is current
        return build_page_data(db, window), False
    key = (_db_identity(db), last_updated, window, date.today())
    return _cache.get_or_build(key, lambda: build_page_data(db, window))


def clear() -> None:
    _cache.clear()


def stats() -> dict:
    return _cache.stats()


def warm(db_path: Path) -> None:
    """Build the default 12-month view now, off the request path. Never raises (see bess_cache.warm)."""
    try:
        started = time.perf_counter()
        conn = connect(db_path)
        try:
            _, from_cache = get_page_data(conn, latest_fetch_ts(conn) or "", DEFAULT_WINDOW)
        finally:
            conn.close()
        logger.info("ppa cache: default view %s in %.0f ms", "already warm" if from_cache else "built",
                    (time.perf_counter() - started) * 1000)
    except Exception:  # noqa: BLE001
        logger.exception("ppa cache: warming failed (the page will build on first visit instead)")

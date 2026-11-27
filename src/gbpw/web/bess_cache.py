"""
BESS Analytics page data, computed once per refresh instead of once per view.

Why: on the AWS instance (911 MB RAM, a 3 GB database) the page's EAC/BM aggregate queries read ~80k `eac_results`
rows plus the matching `bm_cashflows` rows, and when those pages are not in the (small) OS cache that is 2-3 s of
disk reads on every visit -- even though nothing changes between background-refresh cycles (every 5 minutes).

What: the data the template needs (everything except the `request`) is memoised per
(database, last fetch timestamp, window, auction_day, today). Any new fetch changes the timestamp, so a cached
entry can never outlive the data it was built from. background_refresh.py calls `warm()` after each cycle to
build the default view off the request path, so the first visitor after a refresh gets a cache hit too.

Rules that keep it correct:
  * no freshness signal (empty fetch_log) -> nothing is cached;
  * entries are shared between threads and must be treated as read-only (the template only reads them);
  * a small LRU, so the cache cannot grow with the number of window/auction_day combinations.
"""

from __future__ import annotations

import logging
import sqlite3
import threading
import time
from collections import OrderedDict
from datetime import date, timedelta
from pathlib import Path

from .. import bm_metrics, eac_metrics
from ..storage import connect, latest_fetch_ts
from . import charts_bess

logger = logging.getLogger("gbpw.web.bess_cache")

MAX_ENTRIES = 12
DEFAULT_WINDOW = 7
DEFAULT_AUCTION_DAY = "today"

_cache: OrderedDict[tuple, dict] = OrderedDict()
# One build at a time. Two visitors arriving together after a refresh would otherwise both run the same ~3 s of
# queries on a small server; the second now waits and then simply finds the first one's result.
_build_lock = threading.Lock()
_lock = threading.Lock()  # guards the dict and counters only; never held while building
_stats = {"hits": 0, "misses": 0}


def latest_settled_date(db: sqlite3.Connection) -> date | None:
    """MAX(sd) in eac_results, capped at today (None if no rows at all --
    preserved as-is so the page's own "No EAC data ingested yet" check
    still works). eac_results can now genuinely hold a day-ahead row for
    tomorrow (background_refresh.py's EAC ingest window runs one day past
    `today` on purpose -- see its own comment), so the raw MAX(sd) is no
    longer always "the latest settled day"; the window picker and the
    "Data to ..." stamp both mean the latter, not "including tomorrow's
    still-clearing auction".
    """
    latest = eac_metrics.latest_available_date(db)
    return min(latest, date.today()) if latest else None


def window_dates(db: sqlite3.Connection, window: int) -> tuple[date, date]:
    end = latest_settled_date(db) or date.today()
    start = end - timedelta(days=window - 1)
    return start, end


def normalise_auction_day(auction_day: str) -> str:
    return auction_day if auction_day in ("today", "tomorrow") else "today"


def build_page_data(db: sqlite3.Connection, window: int, auction_day: str) -> dict:
    """Everything bess_analytics.html needs except `request` / `active_nav`. This is the expensive part."""
    auction_day = normalise_auction_day(auction_day)
    start, end = window_dates(db, window)

    summary = eac_metrics.market_summary(db, start, end)
    dist = eac_metrics.distribution(db, start, end)
    activity = bm_metrics.bm_activity(db, start, end)

    # Independent of `window` above by design -- see the plan this shipped
    # from. The window picker drives EAC summary + BM activity together;
    # "today's auctions" is EAC-only and meant to be glanced at repeatedly
    # through the day, so it must not move when someone picks a different
    # window to analyze trends with.
    #
    # EAC auctions clear day-ahead -- by the time "today" is well underway,
    # tomorrow's auction has typically already cleared and is sitting in
    # eac_results too, so a user glancing at this card mid-day can easily
    # land on tomorrow's figures without realising the card moved. Rather
    # than silently pick one, `auction_day` lets the user flip between the
    # two explicitly -- both cards are labelled with the actual calendar
    # date they show (see bess_analytics.html), not just "Today"/"Tomorrow".
    today = date.today()
    tomorrow = today + timedelta(days=1)
    selected_day = tomorrow if auction_day == "tomorrow" else today
    today_revenue = eac_metrics.daily_revenue_by_participant(db, selected_day)

    # A donut can't represent a negative share of a whole -- clearing_price
    # can be genuinely negative (a unit paying to provide response), so
    # split those out rather than clamp or hide them from today_revenue
    # itself. Both lists stay ordered by revenue_gbp (already sorted by
    # the metrics query), so slice[:8] below is really the top 8.
    positive_participants = [r for r in today_revenue["by_participant"] if r["revenue_gbp"] > 0]
    non_positive_participants = [r for r in today_revenue["by_participant"] if r["revenue_gbp"] <= 0]
    donut_colors = charts_bess.donut_colors(len(positive_participants))
    positive_total_gbp = sum(r["revenue_gbp"] for r in positive_participants) or 1.0
    today_revenue_legend = [
        {"participant": r["participant"], "color": c, "pct": r["revenue_gbp"] / positive_total_gbp * 100}
        for r, c in zip(positive_participants[:8], donut_colors[:8])
    ]

    return {
        "window": window,
        "start": start,
        "end": end,
        "latest_available": latest_settled_date(db),
        "summary": summary,
        "dist": dist,
        "activity": activity,
        "today": today,
        "tomorrow": tomorrow,
        "auction_day": auction_day,
        "selected_day": selected_day,
        "today_revenue": today_revenue,
        "today_revenue_svg": charts_bess.daily_revenue_donut_svg(positive_participants),
        "today_revenue_legend": today_revenue_legend,
        "non_positive_participants": non_positive_participants,
        "non_positive_total_gbp": sum(r["revenue_gbp"] for r in non_positive_participants),
        "service_types": [r["service_type"] for r in summary["by_service_type"]],
        "market_summary_svg": charts_bess.market_summary_bars_svg(summary["by_service_type"]),
        "distribution_svg": charts_bess.distribution_histogram_svg(dist),
        "leaderboard_svg": charts_bess.leaderboard_bars_svg(activity["leaderboard"]),
        "service_type_colors": charts_bess.service_type_colors([r["service_type"] for r in summary["by_service_type"]]),
    }


def _db_identity(db: sqlite3.Connection) -> str:
    # Two databases must never share entries (tests and `gbpw serve` use many files); the file path tells them apart.
    row = db.execute("PRAGMA database_list").fetchone()
    return (row[2] if row and row[2] else ":memory:")


def get_page_data(db: sqlite3.Connection, last_updated: str, window: int, auction_day: str) -> tuple[dict, bool]:
    """(page data, served_from_cache). `last_updated` is storage.latest_fetch_ts(); callers already have it."""
    auction_day = normalise_auction_day(auction_day)
    if not last_updated:  # nothing tells us when the data last changed, so we cannot know a cached copy is current
        return build_page_data(db, window, auction_day), False

    key = (_db_identity(db), last_updated, window, auction_day, date.today())

    def lookup() -> dict | None:
        with _lock:
            hit = _cache.get(key)
            if hit is not None:
                _cache.move_to_end(key)
                _stats["hits"] += 1
            return hit

    hit = lookup()  # the common case never queues behind someone else's build
    if hit is not None:
        return hit, True
    with _build_lock:
        hit = lookup()  # whoever held the build lock may just have built exactly this entry
        if hit is not None:
            return hit, True
        data = build_page_data(db, window, auction_day)
        with _lock:
            _stats["misses"] += 1
            _cache[key] = data
            while len(_cache) > MAX_ENTRIES:
                _cache.popitem(last=False)
        return data, False


def clear() -> None:
    with _lock:
        _cache.clear()
        _stats["hits"] = _stats["misses"] = 0


def stats() -> dict:
    with _lock:
        return {"entries": len(_cache), **_stats}


def warm(db_path: Path) -> None:
    """Build the default view (7 days, today's auctions) now, off the request path. Never raises: this runs after a
    refresh cycle and a failure here must not look like a failed refresh -- the page just builds on first visit."""
    try:
        started = time.perf_counter()
        conn = connect(db_path)
        try:
            _, from_cache = get_page_data(conn, latest_fetch_ts(conn) or "", DEFAULT_WINDOW, DEFAULT_AUCTION_DAY)
        finally:
            conn.close()
        logger.info("bess cache: default view %s in %.0f ms", "already warm" if from_cache else "built",
                    (time.perf_counter() - started) * 1000)
    except Exception:  # noqa: BLE001
        logger.exception("bess cache: warming failed (the page will build on first visit instead)")

"""
BESS Analytics: EAC market summary (always-on, bounded regardless of
participant count) + BM leaderboard (cashflow-only, see bm_metrics.py) +
a search-driven "Selected participants" detail, backed by two small JSON
endpoints since pre-rendering detail for thousands of participants isn't
feasible server-side.
"""

from __future__ import annotations

import logging
import sqlite3
import time
from pathlib import Path

from fastapi import APIRouter, Depends, Query, Request
from fastapi.responses import HTMLResponse

from .. import bm_metrics, eac_metrics
from ..storage import latest_fetch_ts
from .assets import make_templates
from . import bess_cache, http_cache
from .deps import get_db

logger = logging.getLogger("gbpw.web.routes_bess")
SLOW_RENDER_SECONDS = 1.5

router = APIRouter()

TEMPLATES_DIR = Path(__file__).resolve().parent / "templates"
templates = make_templates(TEMPLATES_DIR)
# Jinja's built-in '%.0f'|format has no thousands-separator equivalent --
# every large number on this page (MW volumes, £ revenue) needs one.
templates.env.filters["commas"] = lambda v, decimals=0: f"{v:,.{decimals}f}"


# Kept under their old names: the detail endpoint below (and anything importing them) uses the same window maths.
_latest_settled_date = bess_cache.latest_settled_date
_window_dates = bess_cache.window_dates


@router.get("/bess", response_class=HTMLResponse)
def bess_page(request: Request, window: int = 7, auction_day: str = "today", service: str = "",
              db: sqlite3.Connection = Depends(get_db)):
    started = time.perf_counter()
    # Cheap freshness check before any of the real queries below -- see
    # http_cache.py. The ETag has to cover window/auction_day too, not
    # just last_updated, since those change the rendered output on their
    # own regardless of whether any new data has landed.
    last_updated = latest_fetch_ts(db) or ""
    freshness_ms = (time.perf_counter() - started) * 1000
    etag = http_cache.etag_for(last_updated, window, auction_day, service)
    cached = http_cache.not_modified(request, etag)
    if cached is not None:
        return cached

    # The expensive part (EAC/BM aggregates + charts) is shared between visitors and rebuilt only when new data
    # lands -- see bess_cache.py. Only the per-request bits (request, nav state) are added here.
    data, from_cache = bess_cache.get_page_data(db, last_updated, window, auction_day, service)
    data_ms = (time.perf_counter() - started) * 1000 - freshness_ms
    context = {"request": request, "active_nav": "bess", **data}
    response = templates.TemplateResponse(request, "bess_analytics.html", context)
    http_cache.apply_cache_headers(response, etag)
    total_ms = (time.perf_counter() - started) * 1000
    response.headers["Server-Timing"] = (
        f"fresh;dur={freshness_ms:.0f}, data;dur={data_ms:.0f};desc={'cache' if from_cache else 'built'}, "
        f"render;dur={total_ms - freshness_ms - data_ms:.0f}"
    )
    if total_ms > SLOW_RENDER_SECONDS * 1000:
        logger.warning("/bess slow: %.0f ms (fresh %.0f, data %.0f %s)", total_ms, freshness_ms, data_ms,
                       "cache" if from_cache else "built")
    return response


@router.get("/api/eac/participants/search")
def search_participants(q: str = "", db: sqlite3.Connection = Depends(get_db)) -> list[dict]:
    return [{"participant": p} for p in eac_metrics.search_participants(db, q)]


@router.get("/api/eac/participants/detail")
def participant_detail(
    p: list[str] = Query(default=[]), window: int = 7, db: sqlite3.Connection = Depends(get_db)
) -> dict:
    start, end = _window_dates(db, window)
    eac_detail = eac_metrics.participant_detail(db, p, start, end)

    all_units: list[str] = []
    for entry in eac_detail.values():
        all_units.extend(entry["auction_units"])
    bm_units = bm_metrics.unit_detail(db, sorted(set(all_units)), start, end)

    out = {}
    for participant, entry in eac_detail.items():
        out[participant] = {
            "eac": entry,
            "bm_units": {u: bm_units[u] for u in entry["auction_units"]},
        }
    return out

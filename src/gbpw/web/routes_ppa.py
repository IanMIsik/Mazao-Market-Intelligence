"""
PPA Tools: wind/solar capture price & rate against LCCC's IMRP day-ahead
reference (see ppa_metrics.py, ingest/lccc.py), plus wind curtailment
risk (already ingested for the Live Market Generation tab). Backward-
looking and monthly-granularity by nature -- unlike BESS Analytics'
"today's auctions" card, there's no live/partial figure here, so this
page needs no dedicated background-refresh wiring of its own; it just
reads whatever background_refresh.py's regular cycle (which now also
covers `imrp`, see ingest/__init__.py's ingest_imrp()) has already kept
current.
"""

from __future__ import annotations

import logging
import sqlite3
import time
from pathlib import Path

from fastapi import APIRouter, Depends, Request
from fastapi.responses import HTMLResponse

from ..storage import latest_fetch_ts
from . import ppa_cache
from .assets import make_templates
from .deps import get_db

logger = logging.getLogger("gbpw.web.routes_ppa")
SLOW_RENDER_SECONDS = 1.5

router = APIRouter()

TEMPLATES_DIR = Path(__file__).resolve().parent / "templates"
templates = make_templates(TEMPLATES_DIR)
templates.env.filters["commas"] = lambda v, decimals=0: f"{v:,.{decimals}f}" if v is not None else "—"


@router.get("/ppa", response_class=HTMLResponse)
def ppa_page(request: Request, window: str = ppa_cache.DEFAULT_WINDOW, db: sqlite3.Connection = Depends(get_db)):
    started = time.perf_counter()
    last_updated = latest_fetch_ts(db) or ""
    freshness_ms = (time.perf_counter() - started) * 1000

    # The expensive part (capture-price joins, charts' data) is shared between visitors and rebuilt only when new
    # data lands -- see ppa_cache.py. Only the per-request bits are added here.
    data, from_cache = ppa_cache.get_page_data(db, last_updated, window)
    data_ms = (time.perf_counter() - started) * 1000 - freshness_ms
    response = templates.TemplateResponse(request, "ppa_tools.html", {"request": request, "active_nav": "ppa", **data})
    total_ms = (time.perf_counter() - started) * 1000
    response.headers["Server-Timing"] = (
        f"fresh;dur={freshness_ms:.0f}, data;dur={data_ms:.0f};desc={'cache' if from_cache else 'built'}, "
        f"render;dur={total_ms - freshness_ms - data_ms:.0f}"
    )
    if total_ms > SLOW_RENDER_SECONDS * 1000:
        logger.warning("/ppa slow: %.0f ms (fresh %.0f, data %.0f %s)", total_ms, freshness_ms, data_ms,
                       "cache" if from_cache else "built")
    return response

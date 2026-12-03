"""
FastAPI app factory. Two pages today (GB Power Weekly, BESS Analytics);
adding another follows the same pattern -- a data-layer module at package
root, an APIRouter under web/routes_<page>.py, include_router() here, a
template extending base.html, and a nav-link flip in base.html itself.
"""

from __future__ import annotations

import logging
import os
import sqlite3
from pathlib import Path

import asyncio

from fastapi import Depends, FastAPI, Request
from fastapi.responses import RedirectResponse

from ..storage import DEFAULT_DB_PATH, latest_report_week
from . import auth, routes_admin, routes_bess, routes_forecasts, routes_gbpw, routes_live, routes_ppa, routes_ppa_pricing, routes_usage, usage
from .assets import NoCacheStaticFiles
from .background_refresh import start_background_refresh
from .deps import get_db, make_get_db

STATIC_DIR = Path(__file__).resolve().parent / "static"

DB_PATH_ENV_VAR = "GBPW_DB_PATH"


def create_app(db_path: Path = DEFAULT_DB_PATH) -> FastAPI:
    # Must happen here, not just in cli.py's main() -- `gbpw serve --reload`
    # runs this factory in a subprocess uvicorn starts by importing
    # "gbpw.web.app:create_app_from_env" directly (see create_app_from_env()
    # below), which never executes cli.py's main() body at all. Without a
    # handler configured in *that* process, background_refresh.py's
    # logger.info() calls (confirming each refresh cycle actually ran) are
    # silently swallowed -- confirmed live: the refresh was genuinely
    # running every 5 minutes (real fetch_log rows to prove it), but
    # nothing about it ever reached the terminal. basicConfig() is a
    # no-op if a handler already exists, so calling it again here for the
    # non-reload path is harmless.
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(levelname)s %(message)s")

    app = FastAPI(title="Mazao Energy Data Analytics")
    app.dependency_overrides[get_db] = make_get_db(db_path)
    # Routes that need to fan work out across threads (e.g. /gbpw/build's
    # parallel ingest) need the raw path, not just a Connection -- each
    # worker thread opens its own. Stashed on app.state rather than a
    # second Depends() target since it's a plain value, not a per-request
    # resource with its own lifecycle.
    app.state.db_path = db_path
    app.state.session_secret = auth.load_secret(db_path)
    app.mount("/static", NoCacheStaticFiles(directory=str(STATIC_DIR)), name="static")
    app.include_router(auth.router)
    app.include_router(routes_admin.router)
    app.include_router(routes_usage.router)
    app.include_router(routes_gbpw.router)
    app.include_router(routes_bess.router)
    app.include_router(routes_live.router)
    app.include_router(routes_forecasts.router)
    app.include_router(routes_ppa.router)
    app.include_router(routes_ppa_pricing.router)
    # BESS Analytics' own meta refresh (bess_analytics.html) only shows
    # fresh data if something is re-fetching it -- this is that something.
    app.state.background_refresh_stop = start_background_refresh(db_path)

    @app.middleware("http")
    async def _count_page_views(request: Request, call_next):
        """Usage monitoring (usage.py): one row per visitor per page per half hour, written off the request path."""
        response = await call_next(request)
        try:
            if (request.method == "GET" and response.status_code == 200 and usage.enabled() and usage.clean_path(request.url.path)
                    and "text/html" in response.headers.get("content-type", "")):
                ip, ua = routes_usage.request_facts(request)
                path, referrer, host = request.url.path, request.headers.get("referer"), request.headers.get("host")
                token = request.cookies.get(auth.COOKIE_NAME)
                asyncio.get_running_loop().run_in_executor(None, lambda: usage.record_view(
                    app.state.db_path, app.state.session_secret, ip=ip, ua=ua, path=path, referrer=referrer, host=host, token=token))
        except Exception:  # noqa: BLE001 -- statistics must never break a page
            logging.getLogger("gbpw.web.usage").exception("usage: page-view hook failed")
        return response

    @app.get("/")
    def index(db: sqlite3.Connection = Depends(get_db)):
        # The front door is the latest GB Power Weekly report; BESS only if none has been built yet.
        week = latest_report_week(db)
        return RedirectResponse(url=f"/gbpw/{week.isoformat()}" if week else "/bess")

    return app


def create_app_from_env() -> FastAPI:
    """Factory entrypoint for uvicorn's --reload mode, which spawns a fresh
    subprocess that re-imports this module and can't take Python arguments
    directly -- it needs an "module:factory" import string instead (see
    cli.py's `serve` command). The db path crosses that boundary via an env
    var, set by `serve` before invoking uvicorn.
    """
    db_path = os.environ.get(DB_PATH_ENV_VAR)
    return create_app(Path(db_path) if db_path else DEFAULT_DB_PATH)

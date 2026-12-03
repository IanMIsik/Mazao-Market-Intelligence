"""
Usage monitoring routes: the browser's time reports (POST /usage/ping, public, always 204) and the owner's
page (GET /admin/usage). Who may open the page: see usage.can_view -- an admin who is also in
USAGE_VIEWER_EMAILS (or, if that is unset, in ADMIN_EMAILS). Everyone else gets 403, and nobody sees
it without signing in.
"""

from __future__ import annotations

import asyncio
import json
import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path

from fastapi import APIRouter, Depends, Request
from fastapi.responses import HTMLResponse, RedirectResponse, Response

from . import auth, usage
from .assets import make_templates
from .deps import get_db

templates = make_templates(Path(__file__).resolve().parent / "templates")
router = APIRouter()

PAGE = "/admin/usage"
RANGES = {1: "Today", 7: "7 days", 30: "30 days", 90: "90 days"}
MAX_PING_BYTES = 1024


def request_facts(request: Request) -> tuple[str, str]:
    """(visitor's IP, browser string)."""
    peer = request.client.host if request.client else None
    return usage.real_ip(peer, request.headers.get("x-real-ip")), request.headers.get("user-agent", "")


@router.post("/usage/ping")
async def ping(request: Request) -> Response:
    """The browser's report of time spent on a page. Always 204: it never reveals whether it was stored."""
    if usage.enabled():
        raw = await request.body()
        if 0 < len(raw) <= MAX_PING_BYTES:
            try:
                body = json.loads(raw)
            except ValueError:
                body = None
            ip, ua = request_facts(request)
            state = request.app.state
            token = request.cookies.get(auth.COOKIE_NAME)
            asyncio.get_running_loop().run_in_executor(
                None, lambda: usage.record_ping(state.db_path, state.session_secret, ip=ip, ua=ua, token=token, body=body))
    return Response(status_code=204)


@router.get(PAGE, response_class=HTMLResponse)
def usage_page(request: Request, days: int = 7, admins: int = 0, conn: sqlite3.Connection = Depends(get_db)):
    email = auth._current_user(request, conn)
    if email is None:
        return RedirectResponse(f"/login?next={PAGE}", status_code=303)
    if not usage.can_view(email, auth.is_admin(conn, email)):
        return HTMLResponse("<h1>403</h1><p>This page is private to the site owner.</p>", status_code=403)
    days = days if days in RANGES else 7
    now = datetime.now(timezone.utc)
    end = now.astimezone(usage.LONDON).date()
    start = end - timedelta(days=days - 1)
    data = usage.summary(conn, start, end, include_admins=bool(admins), now=now)
    return templates.TemplateResponse(
        request,
        "admin_usage.html",
        {
            "data": data, "days": days, "ranges": RANGES, "admins": bool(admins), "me": email,
            "tracking": usage.enabled(), "digest_to": usage.report_recipients(),
            "fmt": usage.fmt_duration, "browser": usage.short_browser,
        },
        headers={"Cache-Control": "no-store"},
    )

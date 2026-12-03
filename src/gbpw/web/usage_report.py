"""
The owner's daily usage email: yesterday (London time) and the last 7 days, sent once a day after 07:30
to USAGE_REPORT_EMAIL_TO through the same SMTP settings as the alert emails. It is sent even on a day with
no visits, so a missing email means something is broken, not that nobody came.

A restart never sends it twice: the last day reported is kept in the database (usage_meta). A failed send
is retried on the next check (every minute) until it works.
"""

from __future__ import annotations

import logging
import os
import threading
from datetime import datetime, time as dtime, timedelta, timezone
from pathlib import Path

from ..storage import connect
from . import alerts, usage
from .usage import LONDON, fmt_duration, short_browser

logger = logging.getLogger("gbpw.web.usage_report")

DIGEST_AT = dtime(7, 30)   # London time
CHECK_INTERVAL_SECONDS = 60
META_KEY = "digest_last_day"
SITE = "https://mazao-intelligence.duckdns.org"


def render(day: dict, week: dict, site: str = SITE) -> tuple[str, str]:
    """(subject, plain-text body) from the summaries of one day and of the last seven days."""
    t, w = day["totals"], week["totals"]
    lines = [
        f"Site usage for {day['start']}",
        "",
        f"Visitors            {t['visitor_days']}",
        f"Page views          {t['views']}",
        f"Time on site        {fmt_duration(t['time_s'])} in total, {fmt_duration(t['avg_time_s'])} per visitor",
        f"Sign-ins            {t['logins_ok']} ok, {t['logins_failed']} failed",
        "",
    ]
    if day["pages"]:
        lines.append("Most-viewed pages")
        for p in day["pages"][:8]:
            lines.append(f"  {p['path']:<32} {p['views']:>4} views  {p['visitors']:>3} visitors  {fmt_duration(p['time_s'])}")
        lines.append("")
    if day["users"]:
        lines.append("Signed-in users")
        for u in day["users"]:
            risk = f", {u['risk_minutes']} min in the Risk tool" if u["risk_minutes"] else ""
            lines.append(f"  {u['email']}: {u['logins']} sign-in(s), {fmt_duration(u['time_s'])} on the site{risk}")
        lines.append("")
    failed = [x for x in day["logins"] if not x["ok"]]
    if failed:
        lines.append("Failed sign-ins")
        for x in failed[:10]:
            lines.append(f"  {x['ts'][11:16]} UTC  {x['email'] or '(blank)'}  from {x['ip']}  {short_browser(x['ua'])}  ({x['reason']})")
        lines.append("")
    if day["referrers"]:
        lines.append("Came from: " + ", ".join(f"{r['host']} ({r['views']})" for r in day["referrers"][:5]))
        lines.append("")
    lines += [
        f"Last 7 days: {w['visitor_days']} visitors, {w['views']} page views, {fmt_duration(w['time_s'])} on site, "
        f"{w['logins_ok']} sign-ins ({w['logins_failed']} failed)",
        "",
        f"Full detail (admin sign-in required): {site}/admin/usage",
        "Your own visits (admin accounts, and any address in USAGE_IGNORE_IPS) are not counted.",
    ]
    subject = f"[Mazao] Usage {day['start']}: {t['visitor_days']} visitors, {t['views']} views, {t['logins_ok']} sign-ins"
    if t["logins_failed"]:
        subject += f", {t['logins_failed']} FAILED"
    return subject, "\n".join(lines)


def send_due(db_path: Path, now: datetime | None = None, send=None) -> bool:
    """Sends yesterday's digest if it is due and not yet sent. True if one was sent."""
    recipients = usage.report_recipients()
    if not recipients or not usage.enabled():
        return False
    now = now or datetime.now(timezone.utc)
    local = now.astimezone(LONDON)
    if local.time() < DIGEST_AT:
        return False
    yesterday = local.date() - timedelta(days=1)
    send = send or (lambda subject, body: alerts.send_email(subject, body, to_var="USAGE_REPORT_EMAIL_TO"))
    conn = connect(db_path)
    try:
        row = conn.execute("SELECT value FROM usage_meta WHERE key = ?", (META_KEY,)).fetchone()
        if row and row[0] >= yesterday.isoformat():
            return False
        day = usage.summary(conn, yesterday, yesterday, now=now)
        week = usage.summary(conn, yesterday - timedelta(days=6), yesterday, now=now)
        subject, body = render(day, week, os.environ.get("PUBLIC_BASE_URL", SITE).rstrip("/"))
        if not send(subject, body):
            return False
        conn.execute("INSERT INTO usage_meta (key, value) VALUES (?, ?) ON CONFLICT (key) DO UPDATE SET value = excluded.value",
                     (META_KEY, yesterday.isoformat()))
        conn.commit()
        usage.prune(conn, local.date())
        return True
    finally:
        conn.close()


def start_digest(db_path: Path, stop: threading.Event, interval_seconds: float = CHECK_INTERVAL_SECONDS) -> threading.Thread | None:
    if not usage.report_recipients():
        logger.info("usage digest: USAGE_REPORT_EMAIL_TO not set -- no daily usage email")
    elif alerts._smtp_settings("USAGE_REPORT_EMAIL_TO") is None:
        logger.warning("usage digest: SMTP_HOST not set -- the daily usage email cannot be sent")

    def _loop() -> None:
        while not stop.wait(interval_seconds):
            try:
                send_due(db_path)
            except Exception:  # noqa: BLE001 -- the digest must never take anything else down
                logger.exception("usage digest: check failed")

    thread = threading.Thread(target=_loop, name="usage-digest", daemon=True)
    thread.start()
    return thread

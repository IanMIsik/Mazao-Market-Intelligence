"""
Site usage monitoring for the owner: how many people visit, which pages, how long they stay, who signs
in and when. Seen only on /admin/usage (see routes_usage.py) and in a daily email (usage_report.py).

What is recorded, and what is not:
  * Page views: one row per visitor per page per 30 minutes (an auto-refreshing page does not count as
    a new view each time). Path only -- never the query string. Bots, static files and API calls are skipped.
  * The visitor is a keyed hash of IP + browser + the day, so a day's visitors can be counted but nobody
    can be followed from one day to the next, and the IP itself is not stored with page views.
  * Time on a page: usage.js reports "seconds the tab was visible / the visitor was active" every 30 s.
  * Sign-ins (and failed attempts) with the IP and browser, because that is what you want when something
    looks wrong; the signed-in email is attached to that person's views and time.
  * /risk (served by another container): the minutes in which a signed-in user made a request.
  Everything is deleted after USAGE_RETENTION_DAYS (90).

Settings (environment):
  USAGE_TRACKING          1 (default) / 0 to switch recording off
  USAGE_VIEWER_EMAILS     who may open /admin/usage; unset -> the ADMIN_EMAILS accounts; neither set -> any admin
  USAGE_REPORT_EMAIL_TO   where the daily digest goes (needs the SMTP_* settings of the alert emails)
  USAGE_IGNORE_IPS        comma-separated IPs never recorded (your own, so testing does not count)
  USAGE_RETENTION_DAYS    default 90
"""

from __future__ import annotations

import hashlib
import hmac
import ipaddress
import logging
import os
import re
import sqlite3
import threading
import time
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo

from ..storage import connect

logger = logging.getLogger("gbpw.web.usage")

LONDON = ZoneInfo("Europe/London")
PAGE_GAP_SECONDS = 30 * 60      # the same visitor opening the same page again within this is not a new view
PING_MIN_GAP_SECONDS = 2        # a visitor cannot make us store more than one time report per page every 2 s
MAX_REPORT_SECONDS = 120        # one time report never claims more than this (a tick is 30 s; background tabs lag)
SKIP_PREFIXES = ("/static", "/usage", "/auth", "/admin", "/login", "/logout", "/risk", "/favicon.ico")
_BOTS = re.compile(r"bot|crawl|spider|slurp|monitor|uptime|pingdom|curl|wget|python-requests|httpx|aiohttp|headless|preview|facebookexternalhit|scan", re.I)
_MOBILE = re.compile(r"Mobi|Android|iPhone|iPad", re.I)
_DATE = re.compile(r"\d{4}-\d{2}-\d{2}")


# ---- settings --------------------------------------------------------------

def enabled() -> bool:
    return os.environ.get("USAGE_TRACKING", "1").strip().lower() not in ("0", "false", "off", "no")


def retention_days() -> int:
    try:
        return max(7, int(os.environ.get("USAGE_RETENTION_DAYS") or 90))
    except ValueError:
        return 90


def _list(var: str) -> list[str]:
    return [v.strip() for v in os.environ.get(var, "").split(",") if v.strip()]


def _emails(var: str) -> set[str]:
    return {e.lower() for e in _list(var)}


def report_recipients() -> list[str]:
    return _list("USAGE_REPORT_EMAIL_TO")


def ignored_ips() -> set[str]:
    return set(_list("USAGE_IGNORE_IPS"))


def viewer_emails() -> set[str]:
    """Who may open the usage page: USAGE_VIEWER_EMAILS, else the ADMIN_EMAILS accounts (the owner's, set by the
    server, not an admin someone was promoted to on the Users page), else empty = any admin."""
    return _emails("USAGE_VIEWER_EMAILS") or _emails("ADMIN_EMAILS")


def can_view(email: str | None, is_admin: bool) -> bool:
    if not email or not is_admin:
        return False
    viewers = viewer_emails()
    return not viewers or email.lower() in viewers


# ---- request facts ---------------------------------------------------------

def real_ip(peer: str | None, forwarded: str | None) -> str:
    """The visitor's address. Behind Nginx (and Docker's bridge) the socket peer is a private address and Nginx
    puts the real one in X-Real-IP; from anywhere else that header is not believed."""
    peer = peer or "unknown"
    try:
        addr = ipaddress.ip_address(peer)
        if (addr.is_private or addr.is_loopback) and forwarded:
            return forwarded.split(",")[0].strip()[:64]
    except ValueError:
        pass
    return peer[:64]


def is_bot(ua: str) -> bool:
    return not ua or bool(_BOTS.search(ua))


def device(ua: str) -> str:
    return "mobile" if _MOBILE.search(ua or "") else "desktop"


def clean_path(path: str | None) -> str | None:
    """The page's name for the statistics, or None for something that is not a page to count."""
    if not path or not path.startswith("/"):
        return None
    path = path.split("?", 1)[0].split("#", 1)[0]
    if any(path == p or path.startswith(p + "/") for p in SKIP_PREFIXES):
        return None
    if len(path) > 1:
        path = path.rstrip("/")
    return _DATE.sub("{date}", path)[:120] or "/"


def referrer_host(referrer: str | None, own_host: str | None) -> str | None:
    """Where the visitor came from, only if it is another site."""
    if not referrer:
        return None
    host = (urlsplit(referrer).hostname or "").lower()
    if not host or host == (own_host or "").split(":")[0].lower():
        return None
    return host[:80]


def visitor_id(secret: bytes, day: str, ip: str, ua: str) -> str:
    return hmac.new(secret, f"usage|{day}|{ip}|{ua}".encode(), hashlib.sha256).hexdigest()[:16]


def london_day(now: datetime) -> str:
    return now.astimezone(LONDON).date().isoformat()


def _iso(now: datetime) -> str:
    return now.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def peek_user(conn: sqlite3.Connection, secret: bytes, token: str | None, now: float | None = None) -> str | None:
    """Who the session cookie belongs to, WITHOUT counting as activity: a time report every 30 s must not keep a
    session alive past its idle timeout (auth.user_from_token touches the session; this does not)."""
    from . import auth  # lazy: auth imports this module

    if not token or "." not in token:
        return None
    sid, _, sig = token.partition(".")
    if not hmac.compare_digest(sig, auth._sign(secret, sid)):
        return None
    now = now if now is not None else time.time()
    row = conn.execute("SELECT email, created, last_seen FROM sessions WHERE id = ?", (sid,)).fetchone()
    if row is None or now - row[2] > auth.idle_seconds() or now - row[1] > auth.max_seconds():
        return None
    return row[0]


# ---- recording -------------------------------------------------------------

_lock = threading.Lock()
_recent_views: dict[tuple[str, str], float] = {}
_recent_pings: dict[tuple[str, str], float] = {}
_risk_seen: set[tuple[str, str]] = set()


def _prune_memory(now: float) -> None:
    if len(_recent_views) > 5000:
        for k in [k for k, t in _recent_views.items() if now - t > PAGE_GAP_SECONDS]:
            del _recent_views[k]
    if len(_recent_pings) > 5000:
        for k in [k for k, t in _recent_pings.items() if now - t > 60]:
            del _recent_pings[k]
    if len(_risk_seen) > 5000:
        _risk_seen.clear()


def record_view(db_path: Path, secret: bytes, *, ip: str, ua: str, path: str, referrer: str | None, host: str | None,
                token: str | None, now: datetime | None = None) -> bool:
    """Counts one page view. Never raises (a broken statistics table must not break a page)."""
    try:
        if not enabled() or ip in ignored_ips() or is_bot(ua):
            return False
        page = clean_path(path)
        if page is None:
            return False
        now = now or datetime.now(timezone.utc)
        day = london_day(now)
        visitor = visitor_id(secret, day, ip, ua)
        t = now.timestamp()
        with _lock:
            _prune_memory(t)
            last = _recent_views.get((visitor, page))
            if last is not None and t - last < PAGE_GAP_SECONDS:
                return False
            _recent_views[(visitor, page)] = t
        conn = connect(db_path)
        try:
            email = peek_user(conn, secret, token, t)
            conn.execute(
                "INSERT INTO usage_views (ts, day, visitor, email, path, ref, device) VALUES (?, ?, ?, ?, ?, ?, ?)",
                (_iso(now), day, visitor, email, page, referrer_host(referrer, host), device(ua)),
            )
            conn.commit()
        finally:
            conn.close()
        return True
    except Exception:  # noqa: BLE001
        logger.exception("usage: could not record a page view")
        return False


def record_ping(db_path: Path, secret: bytes, *, ip: str, ua: str, token: str | None, body: object,
                now: datetime | None = None) -> bool:
    """Stores one browser time report {p: path, v: visible seconds, a: active seconds}. Never raises."""
    try:
        if not enabled() or ip in ignored_ips() or is_bot(ua) or not isinstance(body, dict):
            return False
        page = clean_path(str(body.get("p", ""))[:200])
        try:
            visible = int(min(max(float(body.get("v", 0)), 0), MAX_REPORT_SECONDS))
            active = int(min(max(float(body.get("a", 0)), 0), visible))
        except (TypeError, ValueError):
            return False
        if page is None or visible <= 0:
            return False
        now = now or datetime.now(timezone.utc)
        day = london_day(now)
        visitor = visitor_id(secret, day, ip, ua)
        t = now.timestamp()
        with _lock:
            _prune_memory(t)
            last = _recent_pings.get((visitor, page))
            if last is not None and t - last < PING_MIN_GAP_SECONDS:
                return False
            _recent_pings[(visitor, page)] = t
        conn = connect(db_path)
        try:
            email = peek_user(conn, secret, token, t)
            conn.execute(
                "INSERT INTO usage_pings (ts, day, visitor, email, path, visible_s, active_s) VALUES (?, ?, ?, ?, ?, ?, ?)",
                (_iso(now), day, visitor, email, page, visible, active),
            )
            conn.commit()
        finally:
            conn.close()
        return True
    except Exception:  # noqa: BLE001
        logger.exception("usage: could not record a time report")
        return False


def record_login(conn: sqlite3.Connection, *, email: str, ip: str, ua: str, ok: bool, reason: str = "",
                 now: datetime | None = None) -> None:
    """A sign-in attempt, successful or not. Never raises."""
    try:
        if not enabled():
            return
        now = now or datetime.now(timezone.utc)
        clean = re.sub(r"[\x00-\x1f\x7f]", "", email or "")[:120]
        conn.execute(
            "INSERT INTO usage_logins (ts, day, email, ip, ok, reason, ua) VALUES (?, ?, ?, ?, ?, ?, ?)",
            (_iso(now), london_day(now), clean, ip[:64], int(ok), reason[:60], (ua or "")[:200]),
        )
        conn.commit()
    except Exception:  # noqa: BLE001
        logger.exception("usage: could not record a sign-in")


def record_risk_hit(conn: sqlite3.Connection, email: str, now: datetime | None = None) -> None:
    """A signed-in user's request to /risk (seen through the sign-in check). One row per user per minute."""
    try:
        if not enabled():
            return
        now = now or datetime.now(timezone.utc)
        minute = now.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M")
        with _lock:
            _prune_memory(now.timestamp())
            if (email, minute) in _risk_seen:
                return
            _risk_seen.add((email, minute))
        conn.execute("INSERT OR IGNORE INTO usage_risk_minutes (email, minute, day) VALUES (?, ?, ?)", (email, minute, london_day(now)))
        conn.commit()
    except Exception:  # noqa: BLE001
        logger.exception("usage: could not record /risk use")


def prune(conn: sqlite3.Connection, today: date | None = None) -> None:
    cutoff = ((today or datetime.now(LONDON).date()) - timedelta(days=retention_days())).isoformat()
    for table in ("usage_views", "usage_pings", "usage_logins", "usage_risk_minutes"):
        conn.execute(f"DELETE FROM {table} WHERE day < ?", (cutoff,))
    conn.commit()


# ---- reading ---------------------------------------------------------------

def admin_emails(conn: sqlite3.Connection) -> set[str]:
    """Accounts whose own visits are left out of the statistics (the owner testing the site is not usage)."""
    from . import auth

    out = set(auth.config_admins())
    out.update(r[0] for r in conn.execute("SELECT email FROM users WHERE is_admin = 1"))
    return out


def _not_in(column: str, emails: set[str]) -> tuple[str, list]:
    if not emails:
        return "1=1", []
    marks = ",".join("?" for _ in emails)
    return f"({column} IS NULL OR {column} NOT IN ({marks}))", sorted(emails)


def summary(conn: sqlite3.Connection, start: date, end: date, include_admins: bool = False, now: datetime | None = None) -> dict:
    """Everything the usage page and the email show, for the London days start..end inclusive."""
    now = now or datetime.now(timezone.utc)
    s, e = start.isoformat(), end.isoformat()
    skip = set() if include_admins else admin_emails(conn)
    vw, vp = _not_in("email", skip)
    params = [s, e, *vp]

    days: dict[str, dict] = {}
    d = start
    while d <= end:
        days[d.isoformat()] = {"day": d.isoformat(), "visitors": 0, "views": 0, "time_s": 0, "logins_ok": 0, "logins_failed": 0}
        d += timedelta(days=1)

    for day, n in conn.execute(
        f"SELECT day, COUNT(DISTINCT visitor) FROM (SELECT day, visitor, email FROM usage_views UNION SELECT day, visitor, email FROM usage_pings) "
        f"WHERE day BETWEEN ? AND ? AND {vw} GROUP BY day", params):
        days[day]["visitors"] = n
    for day, n in conn.execute(f"SELECT day, COUNT(*) FROM usage_views WHERE day BETWEEN ? AND ? AND {vw} GROUP BY day", params):
        days[day]["views"] = n
    for day, n in conn.execute(f"SELECT day, COALESCE(SUM(visible_s), 0) FROM usage_pings WHERE day BETWEEN ? AND ? AND {vw} GROUP BY day", params):
        days[day]["time_s"] = n
    lw, lp = _not_in("email", skip)
    for day, ok, n in conn.execute(f"SELECT day, ok, COUNT(*) FROM usage_logins WHERE day BETWEEN ? AND ? AND {lw} GROUP BY day, ok", [s, e, *lp]):
        days[day]["logins_ok" if ok else "logins_failed"] = n

    page_rows: dict[str, dict] = {}
    for path, views, visitors in conn.execute(
            f"SELECT path, COUNT(*), COUNT(DISTINCT visitor) FROM usage_views WHERE day BETWEEN ? AND ? AND {vw} GROUP BY path", params):
        page_rows[path] = {"path": path, "views": views, "visitors": visitors, "time_s": 0}
    for path, secs in conn.execute(
            f"SELECT path, SUM(visible_s) FROM usage_pings WHERE day BETWEEN ? AND ? AND {vw} GROUP BY path", params):
        page_rows.setdefault(path, {"path": path, "views": 0, "visitors": 0, "time_s": 0})["time_s"] = secs
    pages = sorted(page_rows.values(), key=lambda r: (-r["views"], -r["time_s"]))

    referrers = [{"host": h, "views": n} for h, n in conn.execute(
        f"SELECT ref, COUNT(*) FROM usage_views WHERE day BETWEEN ? AND ? AND ref IS NOT NULL AND {vw} GROUP BY ref ORDER BY 2 DESC LIMIT 10", params)]
    mobile = conn.execute(f"SELECT COUNT(*) FROM usage_views WHERE day BETWEEN ? AND ? AND device = 'mobile' AND {vw}", params).fetchone()[0]

    users: dict[str, dict] = {}

    def user(email: str) -> dict:
        return users.setdefault(email, {"email": email, "logins": 0, "last_login": None, "views": 0, "time_s": 0, "risk_minutes": 0, "last_seen": None})

    for email, n, last in conn.execute(
            f"SELECT email, COUNT(*), MAX(ts) FROM usage_logins WHERE day BETWEEN ? AND ? AND ok = 1 AND {lw} GROUP BY email", [s, e, *lp]):
        u = user(email); u["logins"], u["last_login"] = n, last
    for email, n, last in conn.execute(
            f"SELECT email, COUNT(*), MAX(ts) FROM usage_views WHERE day BETWEEN ? AND ? AND email IS NOT NULL AND {vw} GROUP BY email", params):
        u = user(email); u["views"] = n; u["last_seen"] = max(filter(None, [u["last_seen"], last]))
    for email, secs, last in conn.execute(
            f"SELECT email, SUM(visible_s), MAX(ts) FROM usage_pings WHERE day BETWEEN ? AND ? AND email IS NOT NULL AND {vw} GROUP BY email", params):
        u = user(email); u["time_s"] = secs; u["last_seen"] = max(filter(None, [u["last_seen"], last]))
    for email, n, last in conn.execute(
            f"SELECT email, COUNT(*), MAX(minute) FROM usage_risk_minutes WHERE day BETWEEN ? AND ? AND {lw} GROUP BY email", [s, e, *lp]):
        u = user(email); u["risk_minutes"] = n
        last_ts = last + ":00Z"
        u["last_seen"] = max(filter(None, [u["last_seen"], last_ts]))
    user_list = sorted(users.values(), key=lambda u: (-(u["time_s"] + 60 * u["risk_minutes"]), u["email"]))

    logins = [{"ts": ts, "email": em, "ok": bool(ok), "reason": rs, "ip": ip, "ua": ua} for ts, em, ok, rs, ip, ua in conn.execute(
        f"SELECT ts, email, ok, reason, ip, ua FROM usage_logins WHERE day BETWEEN ? AND ? AND {lw} ORDER BY id DESC LIMIT 40", [s, e, *lp])]
    failed = [{"ip": ip, "count": n, "emails": (emails or "")} for ip, n, emails in conn.execute(
        f"SELECT ip, COUNT(*), GROUP_CONCAT(DISTINCT email) FROM usage_logins WHERE day BETWEEN ? AND ? AND ok = 0 AND {lw} GROUP BY ip ORDER BY 2 DESC LIMIT 10", [s, e, *lp])]

    online_since = _iso(now - timedelta(seconds=120))
    online = [{"path": p, "email": em} for p, em in conn.execute(
        f"SELECT path, email FROM usage_pings WHERE id IN (SELECT MAX(id) FROM usage_pings WHERE ts >= ? AND {vw} GROUP BY visitor)",
        [online_since, *vp])]

    day_list = list(days.values())
    visitor_days = sum(r["visitors"] for r in day_list)
    time_s = sum(r["time_s"] for r in day_list)
    total_views = sum(r["views"] for r in day_list)
    return {
        "start": s, "end": e, "include_admins": include_admins,
        "days": day_list, "pages": pages, "referrers": referrers, "users": user_list,
        "logins": logins, "failed_by_ip": failed, "online": online,
        "totals": {
            "visitor_days": visitor_days, "views": total_views, "time_s": time_s,
            "avg_time_s": (time_s / visitor_days) if visitor_days else 0,
            "logins_ok": sum(r["logins_ok"] for r in day_list), "logins_failed": sum(r["logins_failed"] for r in day_list),
            "signed_in_users": len(user_list), "mobile_share": (mobile / total_views) if total_views else 0,
        },
    }


def fmt_duration(seconds: float) -> str:
    seconds = int(round(seconds or 0))
    if seconds < 60:
        return f"{seconds}s"
    minutes = seconds // 60
    return f"{minutes // 60}h {minutes % 60:02d}m" if minutes >= 60 else f"{minutes}m {seconds % 60:02d}s"


def short_browser(ua: str | None) -> str:
    ua = ua or ""
    for name, pat in (("Edge", r"Edg/"), ("Chrome", r"Chrome/"), ("Firefox", r"Firefox/"), ("Safari", r"Safari/")):
        if re.search(pat, ua):
            os_name = next((o for o, p in (("Windows", "Windows"), ("Android", "Android"), ("iPhone", "iPhone|iPad"), ("Mac", "Macintosh"), ("Linux", "Linux")) if re.search(p, ua)), "")
            return f"{name} on {os_name}" if os_name else name
    return ua[:40] or "unknown"

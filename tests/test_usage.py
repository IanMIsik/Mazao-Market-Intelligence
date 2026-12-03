import sys
import threading
import time
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

import pytest  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

from gbpw.storage import connect  # noqa: E402
from gbpw.web import auth, usage, usage_report  # noqa: E402
from gbpw.web.app import create_app  # noqa: E402

PW = "correct-horse-battery"
FORM = {"content-type": "application/x-www-form-urlencoded"}
SECRET = b"s" * 32
CHROME = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0 Safari/537.36"
PHONE = "Mozilla/5.0 (iPhone; CPU iPhone OS 17_0 like Mac OS X) AppleWebKit/605.1.15 Mobile/15E148 Safari/604.1"
NOW = datetime(2026, 12, 3, 10, 0, tzinfo=timezone.utc)


@pytest.fixture(autouse=True)
def clean(monkeypatch):
    for var in ("USAGE_TRACKING", "USAGE_VIEWER_EMAILS", "USAGE_REPORT_EMAIL_TO", "USAGE_IGNORE_IPS", "ADMIN_EMAILS", "SESSION_SECRET"):
        monkeypatch.delenv(var, raising=False)
    usage._recent_views.clear()
    usage._recent_pings.clear()
    usage._risk_seen.clear()
    auth._failures.clear()
    monkeypatch.setattr("gbpw.web.app.start_background_refresh", lambda *a, **k: threading.Event())


@pytest.fixture
def db(tmp_path):
    path = tmp_path / "gbpw.db"
    conn = connect(path)
    auth.upsert_user(conn, "owner@example.com", PW, admin=True)
    auth.upsert_user(conn, "other-admin@example.com", PW, admin=True)
    auth.upsert_user(conn, "client@example.com", PW)
    conn.close()
    return path


def view(db, path="/bess", ip="1.1.1.1", ua=CHROME, token=None, now=NOW, referrer=None):
    return usage.record_view(db, SECRET, ip=ip, ua=ua, path=path, referrer=referrer, host="site.test", token=token, now=now)


def rows(db, sql):
    conn = connect(db)
    try:
        return conn.execute(sql).fetchall()
    finally:
        conn.close()


# ---- the pure parts -------------------------------------------------------------

def test_paths_are_cleaned_and_non_pages_skipped():
    assert usage.clean_path("/bess") == "/bess"
    assert usage.clean_path("/bess/") == "/bess"
    assert usage.clean_path("/bess?service=dc") == "/bess"
    assert usage.clean_path("/gbpw/2026-11-01") == "/gbpw/{date}"
    for skipped in ("/static/app.css", "/usage/ping", "/auth/check", "/admin/users", "/login", "/logout", "/favicon.ico", "/risk/", "nonsense", ""):
        assert usage.clean_path(skipped) is None


def test_real_ip_is_trusted_only_from_a_private_peer():
    assert usage.real_ip("172.17.0.1", "203.0.113.9") == "203.0.113.9"          # Docker bridge behind Nginx
    assert usage.real_ip("127.0.0.1", "203.0.113.9, 10.0.0.1") == "203.0.113.9"
    assert usage.real_ip("8.8.4.4", "203.0.113.9") == "8.8.4.4"        # a direct client cannot pick its own address
    assert usage.real_ip(None, None) == "unknown"


def test_bots_and_devices():
    assert usage.is_bot("") and usage.is_bot("Googlebot/2.1") and usage.is_bot("curl/8.0") and usage.is_bot("UptimeRobot/2.0")
    assert not usage.is_bot(CHROME)
    assert usage.device(PHONE) == "mobile" and usage.device(CHROME) == "desktop"


def test_referrer_only_when_from_another_site():
    assert usage.referrer_host("https://www.google.com/search?q=x", "site.test") == "www.google.com"
    assert usage.referrer_host("https://site.test/bess", "site.test") is None
    assert usage.referrer_host(None, "site.test") is None


def test_visitor_id_changes_each_day_and_with_the_browser():
    a = usage.visitor_id(SECRET, "2026-12-03", "1.1.1.1", CHROME)
    assert a == usage.visitor_id(SECRET, "2026-12-03", "1.1.1.1", CHROME)
    assert a != usage.visitor_id(SECRET, "2026-12-04", "1.1.1.1", CHROME)
    assert a != usage.visitor_id(SECRET, "2026-12-03", "1.1.1.2", CHROME)


def test_viewers_default_to_the_admin_emails_setting(monkeypatch):
    assert usage.can_view("someone@example.com", True)                                  # nothing set: any admin
    assert not usage.can_view("someone@example.com", False)
    monkeypatch.setenv("ADMIN_EMAILS", "Owner@Example.com")
    assert usage.can_view("owner@example.com", True) and not usage.can_view("other@example.com", True)
    monkeypatch.setenv("USAGE_VIEWER_EMAILS", "me@example.com")
    assert usage.can_view("me@example.com", True) and not usage.can_view("owner@example.com", True)


# ---- recording ------------------------------------------------------------------

def test_a_page_view_is_counted_once_per_half_hour(db):
    assert view(db)
    assert not view(db, now=NOW + timedelta(minutes=10))          # a refresh of the same page
    assert view(db, now=NOW + timedelta(minutes=31))
    assert view(db, path="/live")
    assert view(db, ip="2.2.2.2")                                 # someone else
    assert len(rows(db, "SELECT * FROM usage_views")) == 4


def test_bots_ignored_addresses_and_the_off_switch_are_not_recorded(db, monkeypatch):
    assert not view(db, ua="Googlebot/2.1")
    assert not view(db, path="/static/app.css")
    monkeypatch.setenv("USAGE_IGNORE_IPS", "9.9.9.9, 8.8.8.8")
    assert not view(db, ip="9.9.9.9")
    monkeypatch.setenv("USAGE_TRACKING", "0")
    assert not view(db, ip="3.3.3.3")
    assert rows(db, "SELECT * FROM usage_views") == []


def test_the_signed_in_email_is_attached_and_the_ip_is_not_stored(db):
    conn = connect(db)
    token = auth.make_token(conn, SECRET, "client@example.com")
    conn.close()
    assert view(db, token=token, referrer="https://www.linkedin.com/")
    email, ref = rows(db, "SELECT email, ref FROM usage_views")[0]
    assert (email, ref) == ("client@example.com", "www.linkedin.com")
    assert "1.1.1.1" not in repr(rows(db, "SELECT * FROM usage_views"))


def test_time_reports_are_capped_and_rate_limited(db):
    ping = lambda body, now=NOW: usage.record_ping(db, SECRET, ip="1.1.1.1", ua=CHROME, token=None, body=body, now=now)  # noqa: E731
    assert ping({"p": "/bess", "v": 30, "a": 20})
    assert not ping({"p": "/bess", "v": 30, "a": 20}, now=NOW + timedelta(seconds=1))      # too soon
    assert ping({"p": "/bess", "v": 99999, "a": 99999}, now=NOW + timedelta(seconds=40))   # capped, active cannot exceed visible
    assert not ping({"p": "/bess", "v": 0, "a": 0}, now=NOW + timedelta(seconds=80))
    assert not ping({"p": "/admin/users", "v": 30, "a": 30}, now=NOW + timedelta(seconds=120))
    assert not ping("not a dict", now=NOW + timedelta(seconds=160))
    assert not ping({"p": "/bess", "v": "abc"}, now=NOW + timedelta(seconds=200))
    assert [tuple(r) for r in rows(db, "SELECT visible_s, active_s FROM usage_pings ORDER BY id")] == [(30, 20), (120, 120)]


def test_time_reports_do_not_keep_a_session_alive(db):
    conn = connect(db)
    token = auth.make_token(conn, SECRET, "client@example.com", now=1000.0)
    sid = token.split(".")[0]
    assert usage.peek_user(conn, SECRET, token, now=1010.0) == "client@example.com"
    assert conn.execute("SELECT last_seen FROM sessions WHERE id = ?", (sid,)).fetchone()[0] == 1000.0   # untouched
    assert usage.peek_user(conn, SECRET, token, now=1000.0 + auth.idle_seconds() + 1) is None
    assert usage.peek_user(conn, SECRET, token[:-3] + "bad", now=1010.0) is None
    conn.close()


# ---- the numbers ----------------------------------------------------------------

def test_summary_counts_and_leaves_admins_out(db):
    conn = connect(db)
    owner = auth.make_token(conn, SECRET, "owner@example.com")
    client = auth.make_token(conn, SECRET, "client@example.com")
    usage.record_login(conn, email="client@example.com", ip="5.5.5.5", ua=CHROME, ok=True, now=NOW)
    usage.record_login(conn, email="client@example.com", ip="5.5.5.5", ua=CHROME, ok=False, reason="wrong password", now=NOW)
    usage.record_login(conn, email="x@evil.test", ip="6.6.6.6", ua="sqlmap", ok=False, reason="unknown account", now=NOW)
    usage.record_login(conn, email="owner@example.com", ip="7.7.7.7", ua=CHROME, ok=True, now=NOW)
    usage.record_risk_hit(conn, "client@example.com", NOW)
    usage.record_risk_hit(conn, "client@example.com", NOW + timedelta(seconds=20))      # same minute: one row
    usage.record_risk_hit(conn, "client@example.com", NOW + timedelta(minutes=2))
    conn.close()
    view(db, path="/bess", ip="1.1.1.1", token=client)
    view(db, path="/gbpw/2026-11-29", ip="2.2.2.2", ua=PHONE, referrer="https://www.google.com/")
    view(db, path="/bess", ip="3.3.3.3", token=owner)                                 # the owner's own visit
    usage.record_ping(db, SECRET, ip="1.1.1.1", ua=CHROME, token=client, body={"p": "/bess", "v": 60, "a": 40}, now=NOW)
    usage.record_ping(db, SECRET, ip="3.3.3.3", ua=CHROME, token=owner, body={"p": "/bess", "v": 90, "a": 90}, now=NOW)

    conn = connect(db)
    s = usage.summary(conn, date(2026, 12, 3), date(2026, 12, 3), now=NOW + timedelta(seconds=30))
    t = s["totals"]
    assert (t["visitor_days"], t["views"], t["time_s"]) == (2, 2, 60)
    assert (t["logins_ok"], t["logins_failed"]) == (1, 2)                          # the owner's sign-in is not counted
    assert t["mobile_share"] == 0.5
    assert {p["path"]: p["views"] for p in s["pages"]} == {"/bess": 1, "/gbpw/{date}": 1}
    assert s["referrers"] == [{"host": "www.google.com", "views": 1}]
    u = s["users"][0]
    assert (u["email"], u["logins"], u["views"], u["time_s"], u["risk_minutes"]) == ("client@example.com", 1, 1, 60, 2)
    assert [x["ip"] for x in s["failed_by_ip"]] == ["5.5.5.5", "6.6.6.6"] or {x["ip"] for x in s["failed_by_ip"]} == {"5.5.5.5", "6.6.6.6"}
    assert [o["email"] for o in s["online"]] == ["client@example.com"]
    withadmins = usage.summary(conn, date(2026, 12, 3), date(2026, 12, 3), include_admins=True, now=NOW)
    assert withadmins["totals"]["views"] == 3 and withadmins["totals"]["logins_ok"] == 2
    conn.close()


def test_old_records_are_deleted(db, monkeypatch):
    view(db, now=NOW - timedelta(days=120))
    view(db, path="/live", now=NOW)
    conn = connect(db)
    usage.prune(conn, NOW.date())
    assert [r[0] for r in conn.execute("SELECT path FROM usage_views")] == ["/live"]
    conn.close()


# ---- through the real app -------------------------------------------------------

def wait_for(db, sql, count, timeout=3.0):
    end = time.time() + timeout
    while time.time() < end:
        found = rows(db, sql)
        if len(found) >= count:
            return found
        time.sleep(0.05)
    return rows(db, sql)


def login(app, email, password=PW):
    c = TestClient(app, follow_redirects=False, headers={"user-agent": CHROME})
    r = c.post("/login", content=f"email={email}&password={password}&next=/", headers=FORM)
    return c, r


def test_logins_good_and_bad_are_recorded(db):
    app = create_app(db)
    c, r = login(app, "client@example.com")
    assert r.status_code == 303
    c2, r2 = login(app, "client@example.com", "wrong-password-here")
    assert r2.status_code == 401
    c3, r3 = login(app, "nobody@example.com")
    got = [tuple(x) for x in rows(db, "SELECT email, ok, reason FROM usage_logins ORDER BY id")]
    assert got == [("client@example.com", 1, ""), ("client@example.com", 0, "wrong password"), ("nobody@example.com", 0, "unknown account")]


def test_a_page_load_is_counted_and_a_time_report_arrives(db):
    app = create_app(db)
    c = TestClient(app, headers={"user-agent": CHROME, "x-real-ip": "203.0.113.5"})
    assert c.get("/gbpw/new").status_code == 200
    got = wait_for(db, "SELECT path, email FROM usage_views", 1)
    assert [tuple(g) for g in got] == [("/gbpw/new", None)]
    assert c.post("/usage/ping", json={"p": "/gbpw/new", "v": 30, "a": 12}).status_code == 204
    assert [tuple(g) for g in wait_for(db, "SELECT visible_s, active_s FROM usage_pings", 1)] == [(30, 12)]
    assert c.post("/usage/ping", content=b"x" * 5000).status_code == 204                 # too big: ignored, never an error
    assert c.post("/usage/ping", content=b"not json").status_code == 204
    assert len(rows(db, "SELECT * FROM usage_pings")) == 1
    assert c.get("/static/usage.js").status_code == 200


def test_the_risk_sign_in_check_counts_minutes(db):
    app = create_app(db)
    c, _ = login(app, "client@example.com")
    assert c.get("/auth/check").status_code == 204
    assert c.get("/auth/check").status_code == 204
    assert len(rows(db, "SELECT * FROM usage_risk_minutes")) == 1
    assert TestClient(app).get("/auth/check").status_code == 401


def test_only_the_owner_can_open_the_usage_page(db, monkeypatch):
    monkeypatch.setenv("ADMIN_EMAILS", "owner@example.com")
    app = create_app(db)
    anon = TestClient(app, follow_redirects=False)
    assert anon.get("/admin/usage").status_code == 303
    client, _ = login(app, "client@example.com")
    assert client.get("/admin/usage").status_code == 403
    other, _ = login(app, "other-admin@example.com")                  # an admin, but not the owner
    assert other.get("/admin/usage").status_code == 403
    assert "/admin/usage" not in other.get("/gbpw/new").text
    owner, _ = login(app, "owner@example.com")
    page = owner.get("/admin/usage?days=30")
    assert page.status_code == 200 and "Who is using the site" in page.text
    assert page.headers["cache-control"] == "no-store"
    assert "/admin/usage" in owner.get("/gbpw/new").text


def test_the_page_shows_what_was_recorded(db, monkeypatch):
    monkeypatch.setenv("ADMIN_EMAILS", "owner@example.com")
    now = datetime.now(timezone.utc)
    view(db, path="/ppa", ip="4.4.4.4", now=now)
    conn = connect(db)
    usage.record_login(conn, email="<script>alert(1)</script>", ip="6.6.6.6", ua=CHROME, ok=False, reason="unknown account", now=now)
    conn.close()
    app = create_app(db)
    owner, _ = login(app, "owner@example.com")
    html = owner.get("/admin/usage").text
    assert "/ppa" in html and "6.6.6.6" in html and "unknown account" in html
    assert "<script>alert(1)</script>" not in html                    # an attacker-chosen account name is escaped


# ---- the daily email ------------------------------------------------------------

def test_the_digest_is_sent_once_a_day_after_0730(db, monkeypatch):
    monkeypatch.setenv("USAGE_REPORT_EMAIL_TO", "owner@example.com")
    view(db, path="/bess", now=datetime(2026, 12, 2, 14, 0, tzinfo=timezone.utc))
    sent = []

    def send(subject, body):
        sent.append((subject, body))
        return True

    assert not usage_report.send_due(db, now=datetime(2026, 12, 3, 7, 0, tzinfo=timezone.utc), send=send)      # too early
    assert usage_report.send_due(db, now=datetime(2026, 12, 3, 7, 31, tzinfo=timezone.utc), send=send)
    assert not usage_report.send_due(db, now=datetime(2026, 12, 3, 12, 0, tzinfo=timezone.utc), send=send)     # already sent today
    assert usage_report.send_due(db, now=datetime(2026, 12, 4, 7, 31, tzinfo=timezone.utc), send=send)          # next day, even with no visits
    assert len(sent) == 2
    subject, body = sent[0]
    assert "Usage 2026-12-02: 1 visitors, 1 views" in subject
    assert "/bess" in body and "/admin/usage" in body
    assert "no visitors" not in sent[1][1] and "0 visitors" in sent[1][0]


def test_a_failed_send_is_retried_and_no_recipient_means_no_email(db, monkeypatch):
    now = datetime(2026, 12, 3, 8, 0, tzinfo=timezone.utc)
    assert not usage_report.send_due(db, now=now, send=lambda s, b: True)                  # no USAGE_REPORT_EMAIL_TO
    monkeypatch.setenv("USAGE_REPORT_EMAIL_TO", "owner@example.com")
    assert not usage_report.send_due(db, now=now, send=lambda s, b: False)                  # SMTP down
    assert usage_report.send_due(db, now=now + timedelta(minutes=1), send=lambda s, b: True)


def test_digest_subject_flags_failed_sign_ins(db, monkeypatch):
    monkeypatch.setenv("USAGE_REPORT_EMAIL_TO", "owner@example.com")
    conn = connect(db)
    at = datetime(2026, 12, 2, 20, 0, tzinfo=timezone.utc)
    usage.record_login(conn, email="x@evil.test", ip="6.6.6.6", ua=CHROME, ok=False, reason="unknown account", now=at)
    conn.close()
    sent = []
    assert usage_report.send_due(db, now=datetime(2026, 12, 3, 8, 0, tzinfo=timezone.utc), send=lambda s, b: sent.append((s, b)) or True)
    assert "1 FAILED" in sent[0][0] and "x@evil.test" in sent[0][1] and "6.6.6.6" in sent[0][1]

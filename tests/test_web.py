import json
import sys
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from fastapi.testclient import TestClient  # noqa: E402

from gbpw.metrics import build_week  # noqa: E402
from gbpw.settlement import week_dates  # noqa: E402
from gbpw.storage import EacRow, PriceRow, connect, upsert_eac_results, upsert_prices, upsert_report  # noqa: E402
from gbpw.web.app import create_app  # noqa: E402

WEEK_ENDING = date(2026, 8, 30)
EAC_START = date(2026, 9, 8)
EAC_END = date(2026, 9, 10)


def _client(db_path):
    return TestClient(create_app(db_path=db_path))


def _seed_gbpw_report(conn, week_ending=WEEK_ENDING, headline="Test week headline."):
    """Seeds a real week of Elexon-style data and builds real facts via
    build_week(), rather than hand-writing a facts dict -- avoids drifting
    out of sync with metrics.py's actual output shape.
    """
    dates = week_dates(week_ending)
    for d in dates:
        rows = []
        for sp in range(1, 49):
            rows.append(PriceRow("n2ex_da", d, sp, "NA", 50.0))
            rows.append(PriceRow("day_ahead", d, sp, "NA", 52.0))
            rows.append(PriceRow("imbalance", d, sp, "latest", 55.0))
            rows.append(PriceRow("wind", d, sp, "NA", 3000.0))
            rows.append(PriceRow("total_generation", d, sp, "NA", 10000.0))
            rows.append(PriceRow("demand", d, sp, "NA", 25000.0))
        upsert_prices(conn, rows)

    facts = build_week(conn, week_ending)
    narrative = {"headline": headline, "byline": "Test byline.", "drivers": ["a", "b", "c"]}
    upsert_report(
        conn,
        week_ending=week_ending,
        facts_json=json.dumps(facts),
        narrative=json.dumps(narrative),
        run_basis=facts["run_basis"],
        built_at=datetime.now(timezone.utc),
    )
    return facts, narrative


def _eac_row(**overrides):
    base = dict(
        neso_id=1, unit_result_id="u1", service_type="Response", auction_product="DCL",
        technology_type="Batteries", auction_unit="AUNIT01", participant="Alpha Energy",
        executed_quantity=10.0, clearing_price=5.0,
        delivery_start="2026-09-08T00:00:00", delivery_end="2026-09-08T00:30:00",
        sd=EAC_START, sp=1, post_code=None,
    )
    base.update(overrides)
    return EacRow(**base)


def test_bess_page_loads_with_seeded_data(tmp_path):
    conn = connect(tmp_path / "test.db")
    upsert_eac_results(conn, [_eac_row()])
    client = _client(tmp_path / "test.db")
    r = client.get("/bess")
    assert r.status_code == 200
    assert "BESS Analytics" in r.text
    assert "Alpha Energy" not in r.text  # not a participant name shown on the aggregate page by default


def test_bess_page_empty_state_when_no_eac_data(tmp_path):
    conn = connect(tmp_path / "test.db")
    conn.close()
    client = _client(tmp_path / "test.db")
    r = client.get("/bess")
    assert r.status_code == 200
    assert "No EAC data ingested" in r.text
    assert "No Balancing Mechanism cashflow matched" in r.text


def test_bess_page_today_card_empty_state_when_nothing_cleared_today(tmp_path):
    # _eac_row() defaults to EAC_START (a fixed historical date), so a
    # normal seeded page has no data for "today" -- no special setup needed.
    conn = connect(tmp_path / "test.db")
    upsert_eac_results(conn, [_eac_row()])
    client = _client(tmp_path / "test.db")
    r = client.get("/bess")
    assert r.status_code == 200
    assert "Today's EAC revenue" in r.text
    assert "No EAC auctions have cleared yet today." in r.text


def test_bess_page_today_card_shows_real_data_and_is_independent_of_window(tmp_path):
    today = date.today()
    conn = connect(tmp_path / "test.db")
    upsert_eac_results(conn, [
        _eac_row(neso_id=1, auction_unit="AUNIT01", participant="Alpha Energy", sd=today,
                  delivery_start=f"{today.isoformat()}T00:00:00", delivery_end=f"{today.isoformat()}T00:30:00"),
    ])
    client = _client(tmp_path / "test.db")

    for window in (7, 30, 90):
        r = client.get(f"/bess?window={window}")
        assert r.status_code == 200
        assert "Today's EAC revenue" in r.text
        assert "No EAC auctions have cleared yet today." not in r.text
        # 10 MW @ £5/MW/h over one 30-minute settlement period -> £25.00,
        # avg clearing price 10*5/10 = £5.00/MW/h, 1 participant.
        assert 'id="kpi-revenue">£25.00<' in r.text
        assert 'id="kpi-avg-price">' in r.text and "£5.00<small>/MW/h</small>" in r.text
        assert 'id="kpi-participants">1<' in r.text
        assert "Alpha Energy" in r.text  # rendered in the donut legend


def test_bess_page_auction_day_toggle_switches_between_today_and_tomorrow(tmp_path):
    # EAC auctions clear day-ahead, so "today" and "tomorrow" can both have
    # real, different data at once -- the toggle must show the right one
    # and label it with its own actual date, not always say "Today".
    today = date.today()
    tomorrow = today + timedelta(days=1)
    conn = connect(tmp_path / "test.db")
    upsert_eac_results(conn, [
        _eac_row(neso_id=1, auction_unit="AUNIT01", participant="Alpha Energy", sd=today,
                  delivery_start=f"{today.isoformat()}T00:00:00", delivery_end=f"{today.isoformat()}T00:30:00"),
        _eac_row(neso_id=2, auction_unit="AUNIT02", participant="Beta Storage", sd=tomorrow,
                  delivery_start=f"{tomorrow.isoformat()}T00:00:00", delivery_end=f"{tomorrow.isoformat()}T00:30:00"),
    ])
    client = _client(tmp_path / "test.db")

    r = client.get("/bess")
    assert r.status_code == 200
    assert "Today's EAC revenue" in r.text
    assert "Alpha Energy" in r.text
    assert "Beta Storage" not in r.text

    r = client.get("/bess?auction_day=tomorrow")
    assert r.status_code == 200
    assert "Tomorrow's EAC revenue" in r.text
    assert "Beta Storage" in r.text
    assert "Alpha Energy" not in r.text
    assert f'&mdash; {tomorrow.strftime("%a %d %b %Y")}' in r.text


def test_bess_page_service_filter_limits_the_donut_to_one_service(tmp_path):
    today = date.today()
    day = dict(sd=today, delivery_start=f"{today.isoformat()}T00:00:00", delivery_end=f"{today.isoformat()}T00:30:00")
    conn = connect(tmp_path / "test.db")
    upsert_eac_results(conn, [
        _eac_row(neso_id=1, auction_unit="AUNIT01", participant="Alpha Energy", auction_product="DCL", **day),
        _eac_row(neso_id=2, auction_unit="AUNIT02", participant="Beta Storage", service_type="Quick Reserve",
                 auction_product="PQR", **day),
    ])
    conn.close()
    client = _client(tmp_path / "test.db")

    r = client.get("/bess?service=dc")
    assert r.status_code == 200
    assert "Dynamic Containment EAC revenue" in r.text
    assert 'id="kpi-participants">1<' in r.text
    assert "Alpha Energy" in r.text and "Beta Storage" not in r.text
    # the other buttons and the window/day links keep the choice
    assert "service=qr" in r.text and "auction_day=tomorrow&amp;service=dc" in r.text

    r = client.get("/bess?service=qr")
    assert "Beta Storage" in r.text and "Alpha Energy" not in r.text

    # Slow Reserve has no auctions in this data -> the card says so rather than showing a blank chart
    r = client.get("/bess?service=sr")
    assert "No Slow Reserve auctions have cleared for today yet." in r.text

    # No filter, and junk, both mean every service.
    for url in ("/bess", "/bess?service=nonsense"):
        r = client.get(url)
        assert "Alpha Energy" in r.text and "Beta Storage" in r.text


def test_bess_page_auction_day_invalid_value_falls_back_to_today(tmp_path):
    conn = connect(tmp_path / "test.db")
    conn.close()
    client = _client(tmp_path / "test.db")
    r = client.get("/bess?auction_day=nonsense")
    assert r.status_code == 200
    assert "Today's EAC revenue" in r.text


def test_gbpw_weekly_page_renders_from_stored_report(tmp_path):
    conn = connect(tmp_path / "test.db")
    _seed_gbpw_report(conn)
    client = _client(tmp_path / "test.db")
    r = client.get(f"/gbpw/{WEEK_ENDING.isoformat()}")
    assert r.status_code == 200
    assert "Test week headline." in r.text


def test_gbpw_single_week_has_no_picker(tmp_path):
    # A dropdown with one option is noise, not a feature -- only show it
    # once there's actually somewhere else to go.
    conn = connect(tmp_path / "test.db")
    _seed_gbpw_report(conn)
    client = _client(tmp_path / "test.db")
    r = client.get(f"/gbpw/{WEEK_ENDING.isoformat()}")
    assert "webnav-week-select" not in r.text


def test_gbpw_multiple_weeks_shows_picker_with_all_weeks_selected_current(tmp_path):
    conn = connect(tmp_path / "test.db")
    _seed_gbpw_report(conn)
    prior_week = date(2026, 8, 23)
    _seed_gbpw_report(conn, week_ending=prior_week, headline="Prior week headline.")
    client = _client(tmp_path / "test.db")

    r = client.get(f"/gbpw/{WEEK_ENDING.isoformat()}")
    assert "webnav-week-select" in r.text
    assert f'value="{WEEK_ENDING.isoformat()}" selected' in r.text
    assert f'value="{prior_week.isoformat()}">' in r.text  # listed, not selected

    r2 = client.get(f"/gbpw/{prior_week.isoformat()}")
    assert f'value="{prior_week.isoformat()}" selected' in r2.text


def test_gbpw_latest_redirects_to_stored_week(tmp_path):
    conn = connect(tmp_path / "test.db")
    _seed_gbpw_report(conn)
    client = _client(tmp_path / "test.db")
    r = client.get("/gbpw", follow_redirects=False)
    assert r.status_code in (302, 307)
    assert r.headers["location"].endswith(WEEK_ENDING.isoformat())


def test_gbpw_404_for_unknown_week(tmp_path):
    conn = connect(tmp_path / "test.db")
    conn.close()
    client = _client(tmp_path / "test.db")
    r = client.get("/gbpw/2099-01-01")
    assert r.status_code == 404


def test_gbpw_422_for_malformed_week_ending(tmp_path):
    conn = connect(tmp_path / "test.db")
    conn.close()
    client = _client(tmp_path / "test.db")
    r = client.get("/gbpw/not-a-date")
    assert r.status_code == 422


def test_gbpw_new_form_renders(tmp_path):
    conn = connect(tmp_path / "test.db")
    conn.close()
    client = _client(tmp_path / "test.db")
    r = client.get("/gbpw/new")
    assert r.status_code == 200
    assert "Build report" in r.text


def test_gbpw_new_form_prefills_week_ending_from_query(tmp_path):
    conn = connect(tmp_path / "test.db")
    conn.close()
    client = _client(tmp_path / "test.db")
    r = client.get("/gbpw/new?week_ending=2026-08-23")
    assert 'value="2026-08-23"' in r.text


def test_gbpw_build_rejects_malformed_date_without_ingesting(tmp_path):
    conn = connect(tmp_path / "test.db")
    conn.close()
    client = _client(tmp_path / "test.db")
    r = client.get("/gbpw/build?week_ending=not-a-date")
    assert r.status_code == 200  # re-renders the form, doesn't redirect
    assert "isn&#39;t a valid date" in r.text or "isn't a valid date" in r.text


def test_gbpw_build_rejects_non_sunday(tmp_path):
    conn = connect(tmp_path / "test.db")
    conn.close()
    client = _client(tmp_path / "test.db")
    r = client.get("/gbpw/build?week_ending=2026-08-25")  # a Tuesday
    assert r.status_code == 200
    assert "Sunday" in r.text


def test_gbpw_build_rejects_future_week(tmp_path):
    conn = connect(tmp_path / "test.db")
    conn.close()
    client = _client(tmp_path / "test.db")
    r = client.get("/gbpw/build?week_ending=2099-01-04")  # a Sunday, far in the future
    assert r.status_code == 200
    assert "hasn&#39;t finished yet" in r.text or "hasn't finished yet" in r.text


def test_participant_search_api_returns_matching_json(tmp_path):
    conn = connect(tmp_path / "test.db")
    upsert_eac_results(conn, [
        _eac_row(neso_id=1, participant="Alpha Energy"),
        _eac_row(neso_id=2, participant="Beta Storage", auction_unit="AUNIT02"),
    ])
    client = _client(tmp_path / "test.db")
    r = client.get("/api/eac/participants/search", params={"q": "alpha"})
    assert r.status_code == 200
    assert r.json() == [{"participant": "Alpha Energy"}]


def test_participant_detail_api_handles_multiple_p_params(tmp_path):
    conn = connect(tmp_path / "test.db")
    upsert_eac_results(conn, [
        _eac_row(neso_id=1, participant="Alpha Energy", auction_unit="AUNIT01"),
        _eac_row(neso_id=2, participant="Beta Storage", auction_unit="AUNIT02"),
    ])
    client = _client(tmp_path / "test.db")
    r = client.get("/api/eac/participants/detail", params=[("p", "Alpha Energy"), ("p", "Beta Storage"), ("window", 7)])
    assert r.status_code == 200
    data = r.json()
    assert set(data.keys()) == {"Alpha Energy", "Beta Storage"}
    assert data["Alpha Energy"]["eac"]["total_cleared_mw"] == 10.0


def test_index_falls_back_to_bess_when_no_report_built(tmp_path):
    conn = connect(tmp_path / "test.db")
    conn.close()
    client = _client(tmp_path / "test.db")
    r = client.get("/", follow_redirects=False)
    assert r.status_code in (302, 307)
    assert r.headers["location"] == "/bess"


def test_index_opens_latest_gb_power_weekly(tmp_path):
    conn = connect(tmp_path / "test.db")
    upsert_report(conn, date(2026, 10, 25), "{}", "{}", "", published=True)
    upsert_report(conn, date(2026, 11, 1), "{}", "{}", "", published=True)
    conn.close()
    client = _client(tmp_path / "test.db")
    r = client.get("/", follow_redirects=False)
    assert r.status_code in (302, 307)
    assert r.headers["location"] == "/gbpw/2026-11-01"


def test_weekly_report_has_sign_in_link_that_lands_on_the_kpi_tool(tmp_path):
    conn = connect(tmp_path / "test.db")
    _seed_gbpw_report(conn)
    conn.close()
    page = _client(tmp_path / "test.db").get(f"/gbpw/{WEEK_ENDING.isoformat()}").text
    # A plain /login, with no ?next=, so signing in goes to the default: the Portfolio Risk KPI tool.
    assert 'href="/login"' in page and "Sign in" in page


def test_report_top_bar_wraps_so_sign_in_cannot_be_pushed_off_screen(tmp_path):
    """Brand + 5 tabs + tools (new report, PDF, week picker, sign in) are wider than most screens: the bar must flow
    onto a second row instead of overflowing. (Seen live: Sign in sat at x=1134 on a 900px screen.)"""
    conn = connect(tmp_path / "test.db")
    _seed_gbpw_report(conn)
    conn.close()
    page = _client(tmp_path / "test.db").get(f"/gbpw/{WEEK_ENDING.isoformat()}").text
    import re
    wrap = re.search(r"\.webnav-wrap \{([^}]*)\}", page).group(1)
    tools = re.search(r"\.webnav-tools \{([^}]*)\}", page).group(1)
    assert "flex-wrap:wrap" in wrap and "flex-wrap:wrap" in tools
    assert 'class="webnav-newlink" href="/login"' in page


def test_live_market_page_empty_state_with_no_data(tmp_path):
    conn = connect(tmp_path / "test.db")
    conn.close()
    client = _client(tmp_path / "test.db")
    r = client.get("/live")
    assert r.status_code == 200
    assert "LIVE" in r.text and "MARKET" in r.text
    assert "No wind data for this day yet." in r.text


def test_live_market_page_shows_todays_latest_value(tmp_path):
    today = date.today()
    conn = connect(tmp_path / "test.db")
    upsert_prices(conn, [
        PriceRow("demand", today, 1, "NA", 24000.0),
        PriceRow("demand", today, 2, "NA", 25000.0),
    ])
    client = _client(tmp_path / "test.db")
    r = client.get("/live")
    assert r.status_code == 200
    assert "25.00" in r.text  # latest (SP2), GW-converted, not the SP1 value
    assert "SP2" in r.text


def test_live_market_nav_link_is_live(tmp_path):
    conn = connect(tmp_path / "test.db")
    conn.close()
    client = _client(tmp_path / "test.db")
    r = client.get("/live")
    assert 'href="/live" class="on"' in r.text


# Fixed "today" for the day-picker tests below -- monkeypatched onto
# routes_live's own london_today() reference so these pass regardless of
# what real-world day the suite happens to run on (a plain date.today()/
# london_today() call, like the KPI test above uses, would only have a
# past day to pick from on 6 of 7 real calendar days -- Monday has none,
# since week_so_far() is None that day by design).
_TODAY = date(2026, 9, 17)  # a Thursday
_YESTERDAY = date(2026, 9, 16)  # Wednesday -- the day-picker's target


def _patch_today(monkeypatch):
    import gbpw.web.routes_live as routes_live_module
    monkeypatch.setattr(routes_live_module, "london_today", lambda: _TODAY)


def test_live_market_day_picker_shows_selected_past_days_chart_data(tmp_path, monkeypatch):
    _patch_today(monkeypatch)
    conn = connect(tmp_path / "test.db")
    upsert_prices(conn, [
        PriceRow("demand", _TODAY, 1, "NA", 30000.0),
        PriceRow("demand", _YESTERDAY, 1, "NA", 21000.0),
    ])
    client = _client(tmp_path / "test.db")

    r_today = client.get("/live")
    assert "30.00" in r_today.text  # today's demand KPI, GW-converted
    assert "Actual 21000 MW" not in r_today.text  # yesterday's chart value shouldn't leak into today's view

    r_past = client.get(f"/live?day={_YESTERDAY.isoformat()}")
    assert r_past.status_code == 200
    assert "Actual 21000 MW" in r_past.text  # the selected day's own demand chart data (chart-hit <title>)
    assert _YESTERDAY.strftime("%a %d %b %Y") in r_past.text  # view_date_label in the chart captions


def test_live_market_day_picker_kpi_row_stays_live_on_a_past_day(tmp_path, monkeypatch):
    # The top KPI row is always today's state regardless of which day's
    # charts are selected -- see routes_live.py's own module docstring.
    _patch_today(monkeypatch)
    conn = connect(tmp_path / "test.db")
    upsert_prices(conn, [
        PriceRow("demand", _TODAY, 1, "NA", 30000.0),
        PriceRow("demand", _YESTERDAY, 1, "NA", 21000.0),
    ])
    client = _client(tmp_path / "test.db")

    r = client.get(f"/live?day={_YESTERDAY.isoformat()}")
    assert "30.00" in r.text  # KPI row's own value, still today's, even while viewing yesterday's charts


def test_live_market_day_picker_invalid_value_falls_back_to_today(tmp_path, monkeypatch):
    _patch_today(monkeypatch)
    conn = connect(tmp_path / "test.db")
    upsert_prices(conn, [PriceRow("demand", _TODAY, 1, "NA", 30000.0)])
    client = _client(tmp_path / "test.db")

    for bad_day in ["garbage", "2099-01-01", "2026-09-01"]:  # last two are real dates, just outside this week
        r = client.get(f"/live?day={bad_day}")
        assert r.status_code == 200
        assert "30.00" in r.text  # still today's chart data, not an error or blank page


def test_live_page_reports_where_its_time_went(tmp_path, monkeypatch):
    """Server-Timing lets a slow /live be diagnosed from the browser's network panel."""
    _patch_today(monkeypatch)
    conn = connect(tmp_path / "test.db")
    upsert_prices(conn, [PriceRow("demand", _TODAY, 1, "NA", 30000.0), PriceRow("demand_forecast", _TODAY, 1, "NA", 31000.0)])
    conn.close()
    client = _client(tmp_path / "test.db")
    r = client.get("/live")
    assert r.status_code == 200
    timing = r.headers["server-timing"]
    assert all(part in timing for part in ("fresh;dur=", "data;dur=", "render;dur="))
    # A conditional request still short-circuits before any of the work, and so carries no timing header.
    r2 = client.get("/live", headers={"If-None-Match": r.headers["etag"]})
    assert r2.status_code == 304 and "server-timing" not in r2.headers


# ---- BESS page cache (web/bess_cache.py) ------------------------------------------------------------------------

from gbpw.web import bess_cache  # noqa: E402


@pytest.fixture(autouse=True)
def _fresh_bess_cache():
    bess_cache.clear()
    yield
    bess_cache.clear()


def _log_fetch(conn, ts):
    conn.execute("INSERT INTO fetch_log (series, sd, ok, note, ts) VALUES ('eac', '2026-09-08', 1, '', ?)", (ts,))
    conn.commit()


def _data_source(response):
    """'cache' or 'built', from the Server-Timing header the page sends."""
    return "cache" if "desc=cache" in response.headers["server-timing"] else "built"


def _today_row(neso_id, participant, unit):
    today = date.today()
    return _eac_row(neso_id=neso_id, auction_unit=unit, participant=participant, sd=today,
                    delivery_start=f"{today.isoformat()}T00:00:00", delivery_end=f"{today.isoformat()}T00:30:00")


def test_bess_second_view_is_served_from_cache_and_identical(tmp_path):
    conn = connect(tmp_path / "test.db")
    upsert_eac_results(conn, [_today_row(1, "Alpha Energy", "AUNIT01")])
    _log_fetch(conn, "2026-11-27T10:00:00+00:00")
    client = _client(tmp_path / "test.db")

    first = client.get("/bess")
    second = client.get("/bess")
    assert (_data_source(first), _data_source(second)) == ("built", "cache")
    assert first.text == second.text
    # a different window is its own entry, not a wrong hit
    assert _data_source(client.get("/bess?window=30")) == "built"
    assert _data_source(client.get("/bess?window=30")) == "cache"


def test_bess_cache_is_replaced_when_new_data_lands(tmp_path):
    conn = connect(tmp_path / "test.db")
    upsert_eac_results(conn, [_today_row(1, "Alpha Energy", "AUNIT01")])
    _log_fetch(conn, "2026-11-27T10:00:00+00:00")
    client = _client(tmp_path / "test.db")
    assert "Beta Storage" not in client.get("/bess").text

    # A refresh lands new EAC rows and logs a fetch: the very next view must show them.
    upsert_eac_results(conn, [_today_row(2, "Beta Storage", "AUNIT02")])
    _log_fetch(conn, "2026-11-27T10:05:00+00:00")
    r = client.get("/bess")
    assert _data_source(r) == "built"
    assert "Beta Storage" in r.text


def test_bess_without_any_fetch_log_is_never_cached(tmp_path):
    # No freshness signal -> no way to know a cached copy is still current, so it must not be used.
    conn = connect(tmp_path / "test.db")
    upsert_eac_results(conn, [_today_row(1, "Alpha Energy", "AUNIT01")])
    client = _client(tmp_path / "test.db")
    assert _data_source(client.get("/bess")) == "built"
    upsert_eac_results(conn, [_today_row(2, "Beta Storage", "AUNIT02")])
    r = client.get("/bess")
    assert _data_source(r) == "built" and "Beta Storage" in r.text
    assert bess_cache.stats()["entries"] == 0


def test_bess_cache_does_not_leak_between_databases(tmp_path):
    for name, participant in (("a.db", "Alpha Energy"), ("b.db", "Beta Storage")):
        conn = connect(tmp_path / name)
        upsert_eac_results(conn, [_today_row(1, participant, "AUNIT01")])
        _log_fetch(conn, "2026-11-27T10:00:00+00:00")  # identical timestamp in both
        conn.close()
    a = _client(tmp_path / "a.db").get("/bess")
    b = _client(tmp_path / "b.db").get("/bess")
    assert "Alpha Energy" in a.text and "Beta Storage" not in a.text
    assert "Beta Storage" in b.text and "Alpha Energy" not in b.text
    assert _data_source(b) == "built"


def test_bess_warm_builds_the_default_view_before_anyone_asks(tmp_path):
    conn = connect(tmp_path / "test.db")
    upsert_eac_results(conn, [_today_row(1, "Alpha Energy", "AUNIT01")])
    _log_fetch(conn, "2026-11-27T10:00:00+00:00")
    conn.close()
    bess_cache.warm(tmp_path / "test.db")
    client = _client(tmp_path / "test.db")
    assert _data_source(client.get("/bess")) == "cache"                       # the default URL
    assert _data_source(client.get("/bess?window=7&auction_day=today")) == "cache"
    assert _data_source(client.get("/bess?window=30")) == "built"             # only the default view is pre-built


def test_bess_warm_never_raises(tmp_path, monkeypatch):
    def boom(*a, **k):
        raise RuntimeError("database exploded")
    monkeypatch.setattr(bess_cache, "build_page_data", boom)
    conn = connect(tmp_path / "test.db")
    _log_fetch(conn, "2026-11-27T10:00:00+00:00")
    conn.close()
    bess_cache.warm(tmp_path / "test.db")  # must not propagate into the refresh loop


def test_bess_simultaneous_first_views_build_only_once(tmp_path, monkeypatch):
    import threading
    import time as _time

    conn = connect(tmp_path / "test.db")
    upsert_eac_results(conn, [_today_row(1, "Alpha Energy", "AUNIT01")])
    _log_fetch(conn, "2026-11-27T10:00:00+00:00")
    conn.close()
    real, calls = bess_cache.build_page_data, []

    def slow_build(db, window, auction_day, service=""):
        calls.append(1)
        _time.sleep(0.3)
        return real(db, window, auction_day, service)

    monkeypatch.setattr(bess_cache, "build_page_data", slow_build)
    client = _client(tmp_path / "test.db")
    results = []
    threads = [threading.Thread(target=lambda: results.append(client.get("/bess").status_code)) for _ in range(4)]
    [t.start() for t in threads]
    [t.join() for t in threads]
    assert results == [200] * 4
    assert len(calls) == 1


# ---- PPA page cache (web/ppa_cache.py) --------------------------------------------------------------------------

from gbpw.web import ppa_cache  # noqa: E402


@pytest.fixture(autouse=True)
def _fresh_ppa_cache():
    ppa_cache.clear()
    yield
    ppa_cache.clear()


def _seed_ppa(conn, mw=1000.0):
    d = date.today() - timedelta(days=10)
    upsert_prices(conn, [
        PriceRow("imrp", d, 1, "NA", 100.0), PriceRow("imrp", d, 2, "NA", 50.0),
        PriceRow("wind", d, 1, "NA", mw), PriceRow("wind", d, 2, "NA", 0.0),
    ])


def test_ppa_page_shows_capture_price_and_caches_the_second_view(tmp_path):
    conn = connect(tmp_path / "test.db")
    _seed_ppa(conn)
    _log_fetch(conn, "2026-11-27T10:00:00+00:00")
    client = _client(tmp_path / "test.db")
    first = client.get("/ppa")
    assert first.status_code == 200
    assert "£100.00/MWh captured" in first.text and "133.3%" in first.text  # the figures from ppa_metrics' own example
    second = client.get("/ppa")
    assert (_data_source(first), _data_source(second)) == ("built", "cache")
    assert first.text == second.text


def test_ppa_window_all_and_unknown_windows(tmp_path):
    conn = connect(tmp_path / "test.db")
    _seed_ppa(conn)
    _log_fetch(conn, "2026-11-27T10:00:00+00:00")
    client = _client(tmp_path / "test.db")
    assert client.get("/ppa?window=all").status_code == 200
    # a made-up window renders the default view and shares its cache entry
    default = client.get("/ppa")
    junk = client.get("/ppa?window=nonsense")
    assert junk.status_code == 200 and _data_source(junk) == "cache"
    assert junk.text == default.text


def test_ppa_cache_replaced_when_new_data_lands_and_never_used_without_fetch_log(tmp_path):
    conn = connect(tmp_path / "test.db")
    _seed_ppa(conn, mw=1000.0)
    client = _client(tmp_path / "test.db")
    assert _data_source(client.get("/ppa")) == "built"
    assert _data_source(client.get("/ppa")) == "built"  # no fetch_log row -> no freshness signal -> no caching
    assert ppa_cache.stats()["entries"] == 0

    _log_fetch(conn, "2026-11-27T10:00:00+00:00")
    assert _data_source(client.get("/ppa")) == "built"
    d = date.today() - timedelta(days=10)
    upsert_prices(conn, [PriceRow("wind", d, 2, "NA", 1000.0)])  # now generates in the cheap period too
    _log_fetch(conn, "2026-11-27T10:05:00+00:00")
    r = client.get("/ppa")
    assert _data_source(r) == "built"
    assert "£100.00/MWh captured" not in r.text and "£75.00/MWh captured" in r.text


def test_ppa_warm_prebuilds_the_default_view_and_never_raises(tmp_path, monkeypatch):
    conn = connect(tmp_path / "test.db")
    _seed_ppa(conn)
    _log_fetch(conn, "2026-11-27T10:00:00+00:00")
    conn.close()
    ppa_cache.warm(tmp_path / "test.db")
    client = _client(tmp_path / "test.db")
    assert _data_source(client.get("/ppa")) == "cache"
    assert _data_source(client.get("/ppa?window=3y")) == "built"

    def boom(*a, **k):
        raise RuntimeError("database exploded")
    monkeypatch.setattr(ppa_cache, "build_page_data", boom)
    ppa_cache.clear()
    ppa_cache.warm(tmp_path / "test.db")  # must not propagate into the refresh loop


def test_bess_page_shows_capacity_and_energy_procured_for_total_and_each_slice(tmp_path):
    today = date.today()
    day = dict(sd=today, delivery_start=f"{today.isoformat()}T00:00:00", delivery_end=f"{today.isoformat()}T00:30:00")
    conn = connect(tmp_path / "test.db")
    upsert_eac_results(conn, [
        _eac_row(neso_id=1, auction_unit="AUNIT01", participant="Alpha Energy", executed_quantity=48.0, **day),
        _eac_row(neso_id=2, auction_unit="AUNIT02", participant="Beta Storage", executed_quantity=24.0, **day),
    ])
    conn.close()
    r = _client(tmp_path / "test.db").get("/bess")
    assert r.status_code == 200
    assert 'id="kpi-mwh">36 <small>MWh</small>' in r.text       # (48 + 24) MW x 0.5 h
    assert 'id="kpi-avg-mw">1.5 <small>MW avg</small>' in r.text  # 36 MWh / 24 h
    assert 'data-mwh="24.00"' in r.text and 'data-avg-mw="1.00"' in r.text  # Alpha's slice
    assert "1.0 MW &middot; 24 MWh" in r.text                      # and its legend line


def test_bess_page_shows_the_contracted_volume_through_the_day(tmp_path):
    today = date.today()
    stamp = lambda hh, mm: f"{today.isoformat()}T{hh:02d}:{mm:02d}:00"  # noqa: E731
    conn = connect(tmp_path / "test.db")
    upsert_eac_results(conn, [
        _eac_row(neso_id=1, auction_unit="AUNIT01", participant="Alpha Energy", executed_quantity=40.0, sd=today, sp=1,
                 delivery_start=stamp(0, 0), delivery_end=stamp(0, 30)),
        _eac_row(neso_id=1, auction_unit="AUNIT01", participant="Alpha Energy", executed_quantity=40.0, sd=today, sp=2,
                 delivery_start=stamp(0, 30), delivery_end=stamp(1, 0)),
        _eac_row(neso_id=2, auction_unit="AUNIT02", participant="Beta Storage", service_type="Quick Reserve", auction_product="PQR",
                 executed_quantity=25.0, sd=today, sp=2, delivery_start=stamp(0, 30), delivery_end=stamp(1, 0)),
    ])
    conn.close()
    client = _client(tmp_path / "test.db")
    html = client.get("/bess").text
    assert 'id="volume-card"' in html and "contracted volume through the day" in html
    assert 'aria-label="MW contracted in each settlement period of the day, by participant"' in html
    assert "00:30" in html and "Alpha Energy 40.0 MW" in html and "total 65.0 MW" in html        # period 2: Alpha 40 + Beta 25
    assert "65.0 <small>MW</small>" in html and "at 00:30" in html                                # the peak and when
    assert 'data-view="services"' in html and "Quick Reserve 25.0 MW" in html and "Dynamic Containment 40.0 MW" in html
    # the service filter narrows it, like the donut
    filtered = client.get("/bess?service=qr").text
    assert "Quick Reserve 25.0 MW" in filtered and "Dynamic Containment 40.0 MW" not in filtered
    # nothing contracted -> no card
    assert 'id="volume-card"' not in _client(tmp_path / "empty.db").get("/bess").text

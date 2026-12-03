import sys
from datetime import date
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

import pytest  # noqa: E402

from gbpw import eac_metrics  # noqa: E402
from gbpw.storage import EacRow, connect, upsert_eac_results  # noqa: E402

START = date(2026, 9, 8)
END = date(2026, 9, 10)


def _row(**overrides):
    base = dict(
        neso_id=1,
        unit_result_id="u1",
        service_type="Response",
        auction_product="DCL",
        technology_type="Batteries",
        auction_unit="AUNIT01",
        participant="Alpha Energy",
        executed_quantity=10.0,
        clearing_price=5.0,
        delivery_start="2026-09-08T00:00:00",
        delivery_end="2026-09-08T00:30:00",
        sd=START,
        sp=1,
        post_code=None,
    )
    base.update(overrides)
    return EacRow(**base)


def _seed(conn):
    rows = [
        # Alpha Energy: Response DCL(10@5) + DCH(6@8) + Quick Reserve(4@3) -> total 20
        _row(neso_id=1, participant="Alpha Energy", auction_unit="AUNIT01",
             service_type="Response", auction_product="DCL", executed_quantity=10.0, clearing_price=5.0),
        _row(neso_id=2, participant="Alpha Energy", auction_unit="AUNIT01",
             service_type="Response", auction_product="DCH", executed_quantity=6.0, clearing_price=8.0),
        _row(neso_id=3, participant="Alpha Energy", auction_unit="AUNIT01",
             service_type="Quick Reserve", auction_product="PQR", executed_quantity=4.0, clearing_price=3.0),
        # Beta Storage: Response DRL(30@4) + DRH(20@6) -> total 50
        _row(neso_id=4, participant="Beta Storage", auction_unit="AUNIT02",
             service_type="Response", auction_product="DRL", executed_quantity=30.0, clearing_price=4.0),
        _row(neso_id=5, participant="Beta Storage", auction_unit="AUNIT02", sd=END, sp=1,
             delivery_start="2026-09-10T00:00:00", delivery_end="2026-09-10T00:30:00",
             service_type="Response", auction_product="DRH", executed_quantity=20.0, clearing_price=6.0),
        # Gamma Power: Slow Reserve(5@2) -> total 5
        _row(neso_id=6, participant="Gamma Power", auction_unit="AUNIT03",
             service_type="Slow Reserve", auction_product="PSR", executed_quantity=5.0, clearing_price=2.0),
        # Delta Wind: not a battery -- must be excluded from Batteries-scoped queries
        _row(neso_id=7, participant="Delta Wind", auction_unit="AUNIT04", technology_type="Wind",
             service_type="Response", auction_product="DCL", executed_quantity=100.0, clearing_price=1.0),
    ]
    upsert_eac_results(conn, rows)


def test_market_summary_totals_by_service_type(tmp_path):
    conn = connect(tmp_path / "test.db")
    _seed(conn)
    summary = eac_metrics.market_summary(conn, START, END)
    by_type = {r["service_type"]: r for r in summary["by_service_type"]}
    assert by_type["Response"]["cleared_mw"] == 66.0
    assert by_type["Response"]["participants"] == 2
    assert by_type["Quick Reserve"]["cleared_mw"] == 4.0
    assert by_type["Slow Reserve"]["cleared_mw"] == 5.0
    assert "Delta Wind" not in [p for r in summary["by_service_type"] for p in [r]]  # scoped out via technology
    assert summary["participants_active"] == 3


def test_daily_revenue_by_participant_applies_settlement_hours(tmp_path):
    conn = connect(tmp_path / "test.db")
    _seed(conn)
    revenue = eac_metrics.daily_revenue_by_participant(conn, START)

    # revenue = executed_quantity * clearing_price * 0.5h (clearingPrice is
    # published as £/MW/h, each row is one 30-minute period) -- not the raw
    # product, and only START's rows (Beta's second row lands on END).
    by_participant = {r["participant"]: r for r in revenue["by_participant"]}
    assert by_participant["Alpha Energy"]["revenue_gbp"] == 55.0  # (10*5 + 6*8 + 4*3) * 0.5
    assert by_participant["Beta Storage"]["revenue_gbp"] == 60.0  # 30*4 * 0.5
    assert by_participant["Gamma Power"]["revenue_gbp"] == 5.0    # 5*2 * 0.5
    assert "Delta Wind" not in by_participant  # scoped out via technology_type

    # avg_clearing_price is volume-weighted (raw_sum / cleared_mw), not the
    # revenue figure divided by anything -- same convention as leaderboard().
    assert by_participant["Alpha Energy"]["avg_clearing_price"] == 5.5   # 110/20
    assert by_participant["Beta Storage"]["avg_clearing_price"] == 4.0  # 120/30
    assert by_participant["Gamma Power"]["avg_clearing_price"] == 2.0   # 10/5

    # Ranked descending by revenue, not by cleared MW (Beta > Alpha here
    # despite Alpha clearing at a higher blended price).
    assert [r["participant"] for r in revenue["by_participant"]] == ["Beta Storage", "Alpha Energy", "Gamma Power"]
    assert revenue["total_revenue_gbp"] == 120.0
    assert revenue["total_cleared_mw"] == 55.0
    assert revenue["avg_clearing_price"] == 240 / 55  # market-wide volume-weighted price, not per-participant
    assert revenue["participants_active"] == 3


def test_daily_revenue_by_participant_handles_negative_clearing_price(tmp_path):
    # Confirmed live against NESO's own EAC data: clearingPrice can be
    # negative (a unit paying to provide response) -- revenue must flow
    # through as a real negative figure, not be clamped or dropped.
    conn = connect(tmp_path / "test.db")
    upsert_eac_results(conn, [
        _row(neso_id=10, participant="Epsilon Batteries", auction_unit="AUNIT05",
             service_type="Response", auction_product="DRH", executed_quantity=32.0, clearing_price=-14.99),
    ])
    revenue = eac_metrics.daily_revenue_by_participant(conn, START)
    epsilon = next(r for r in revenue["by_participant"] if r["participant"] == "Epsilon Batteries")
    assert epsilon["revenue_gbp"] == 32.0 * -14.99 * 0.5
    assert epsilon["revenue_gbp"] < 0


def test_daily_revenue_by_participant_empty_day_returns_zeros(tmp_path):
    conn = connect(tmp_path / "test.db")
    _seed(conn)
    revenue = eac_metrics.daily_revenue_by_participant(conn, date(2030, 1, 1))
    assert revenue["by_participant"] == []
    assert revenue["total_revenue_gbp"] == 0.0
    assert revenue["total_cleared_mw"] == 0.0
    assert revenue["avg_clearing_price"] is None
    assert revenue["participants_active"] == 0


def test_market_summary_response_band_split(tmp_path):
    conn = connect(tmp_path / "test.db")
    _seed(conn)
    summary = eac_metrics.market_summary(conn, START, END)
    by_band = {r["band"]: r["cleared_mw"] for r in summary["response_by_band"]}
    assert by_band["Low"] == 40.0   # DCL(10) + DRL(30)
    assert by_band["High"] == 26.0  # DCH(6) + DRH(20)


def test_distribution_bucket_counts(tmp_path):
    conn = connect(tmp_path / "test.db")
    _seed(conn)
    dist = eac_metrics.distribution(conn, START, END, n_buckets=2)
    assert dist["participant_count"] == 3
    assert sum(b["count"] for b in dist["buckets"]) == 3
    # totals per participant: Alpha 20, Beta 50, Gamma 5; width = 50/2 = 25
    assert dist["buckets"][0]["count"] == 2  # Alpha(20), Gamma(5)
    assert dist["buckets"][1]["count"] == 1  # Beta(50)


def test_leaderboard_ordering_and_volume_weighted_price(tmp_path):
    conn = connect(tmp_path / "test.db")
    _seed(conn)
    board = eac_metrics.leaderboard(conn, START, END, top_n=8)
    assert [r["participant"] for r in board] == ["Beta Storage", "Alpha Energy", "Gamma Power"]
    alpha = next(r for r in board if r["participant"] == "Alpha Energy")
    # (10*5 + 6*8 + 4*3) / 20 = 110/20 = 5.5 -- not a flat mean of (5,8,3)=5.33
    assert alpha["avg_clearing_price"] == 5.5


def test_search_participants_case_insensitive_substring_scoped(tmp_path):
    conn = connect(tmp_path / "test.db")
    _seed(conn)
    assert eac_metrics.search_participants(conn, "energy") == ["Alpha Energy"]
    assert eac_metrics.search_participants(conn, "STORAGE") == ["Beta Storage"]
    # Delta Wind matches the substring but is scoped out by technology_type
    assert eac_metrics.search_participants(conn, "delta") == []
    assert eac_metrics.search_participants(conn, "delta", technology_type=None) == ["Delta Wind"]


def test_participant_detail_breakdown(tmp_path):
    conn = connect(tmp_path / "test.db")
    _seed(conn)
    detail = eac_metrics.participant_detail(conn, ["Alpha Energy", "Beta Storage"], START, END)
    assert set(detail.keys()) == {"Alpha Energy", "Beta Storage"}
    assert detail["Alpha Energy"]["total_cleared_mw"] == 20.0
    assert detail["Alpha Energy"]["auction_units"] == ["AUNIT01"]
    assert len(detail["Alpha Energy"]["by_service_type"]) == 3  # DCL, DCH, Quick Reserve rows


def test_empty_range_returns_zeros_not_error(tmp_path):
    conn = connect(tmp_path / "test.db")
    _seed(conn)
    future_start, future_end = date(2030, 1, 1), date(2030, 1, 7)
    summary = eac_metrics.market_summary(conn, future_start, future_end)
    assert summary["by_service_type"] == []
    assert summary["participants_active"] == 0
    assert eac_metrics.leaderboard(conn, future_start, future_end) == []
    assert eac_metrics.distribution(conn, future_start, future_end) == {"buckets": [], "participant_count": 0}
    assert eac_metrics.participant_detail(conn, ["Alpha Energy"], future_start, future_end) == {
        "Alpha Energy": {"by_service_type": [], "total_cleared_mw": 0.0, "auction_units": []}
    }


def test_latest_available_date(tmp_path):
    conn = connect(tmp_path / "test.db")
    assert eac_metrics.latest_available_date(conn) is None
    _seed(conn)
    assert eac_metrics.latest_available_date(conn) == END
    assert eac_metrics.latest_available_date(conn, technology_type="Wind") == START


def test_daily_revenue_by_participant_filters_by_service(tmp_path):
    conn = connect(tmp_path / "test.db")
    _seed(conn)

    # Dynamic Containment = DCL + DCH: only Alpha has those on START (10@5 + 6@8, x0.5h).
    dc = eac_metrics.daily_revenue_by_participant(conn, START, service="dc")
    assert [r["participant"] for r in dc["by_participant"]] == ["Alpha Energy"]
    assert dc["total_revenue_gbp"] == 49.0  # (10*5 + 6*8) * 0.5, the Quick Reserve row is excluded
    assert dc["service"] == "dc"

    # Dynamic Regulation: Beta's DRL row only (its DRH row is on another day).
    dr = eac_metrics.daily_revenue_by_participant(conn, START, service="dr")
    assert [r["participant"] for r in dr["by_participant"]] == ["Beta Storage"]
    assert dr["total_revenue_gbp"] == 60.0

    # Nothing cleared in a service -> empty, not an error.
    br = eac_metrics.daily_revenue_by_participant(conn, START, service="br")
    assert br["by_participant"] == [] and br["total_revenue_gbp"] == 0.0


def test_daily_revenue_by_participant_unknown_service_means_all(tmp_path):
    conn = connect(tmp_path / "test.db")
    _seed(conn)
    everything = eac_metrics.daily_revenue_by_participant(conn, START)
    for junk in (None, "", "nonsense", "dc'; DROP TABLE eac_results; --"):
        assert eac_metrics.daily_revenue_by_participant(conn, START, service=junk)["total_revenue_gbp"]             == everything["total_revenue_gbp"]


def test_daily_revenue_reports_capacity_and_energy_procured(tmp_path):
    conn = connect(tmp_path / "test.db")
    _seed(conn)
    revenue = eac_metrics.daily_revenue_by_participant(conn, START)
    by_p = {r["participant"]: r for r in revenue["by_participant"]}

    # Alpha holds 10 + 6 + 4 MW in one 30-min period: 20 MW x 0.5 h = 10 MWh of availability,
    # averaged over a 24 h day = 10 / 24 MW.
    assert by_p["Alpha Energy"]["procured_mwh"] == 10.0
    assert by_p["Alpha Energy"]["avg_mw"] == 10.0 / 24
    assert by_p["Beta Storage"]["procured_mwh"] == 15.0  # 30 MW x 0.5 h
    # totals are the sum over participants (55 MW-periods x 0.5 h)
    assert revenue["total_procured_mwh"] == 27.5
    assert revenue["total_avg_mw"] == 27.5 / 24
    assert sum(r["procured_mwh"] for r in revenue["by_participant"]) == revenue["total_procured_mwh"]


def test_procured_figures_follow_the_service_filter_and_the_day_length(tmp_path):
    conn = connect(tmp_path / "test.db")
    _seed(conn)
    dc = eac_metrics.daily_revenue_by_participant(conn, START, service="dc")
    assert dc["total_procured_mwh"] == 8.0  # (10 + 6) MW x 0.5 h
    # The clocks go back on 25 Oct 2026: a 25-hour day, so the same MWh is a lower average MW.
    long_day = date(2026, 10, 25)
    upsert_eac_results(conn, [_row(neso_id=50, sd=long_day, delivery_start="2026-10-25T00:00:00",
                                   delivery_end="2026-10-25T00:30:00", executed_quantity=50.0)])
    r = eac_metrics.daily_revenue_by_participant(conn, long_day)
    assert r["total_procured_mwh"] == 25.0 and r["total_avg_mw"] == 1.0


def test_daily_volume_profile_gives_mw_per_period_by_participant_and_service(tmp_path):
    conn = connect(tmp_path / "test.db")
    day = date(2026, 9, 8)
    upsert_eac_results(conn, [
        # Alpha holds DCL 10 MW in periods 1-2 and Quick Reserve 4 MW in period 2; Beta holds DCH 30 MW in period 2.
        _row(neso_id=1, participant="Alpha Energy", auction_unit="AUNIT01", auction_product="DCL", executed_quantity=10.0, sd=day, sp=1),
        _row(neso_id=1, participant="Alpha Energy", auction_unit="AUNIT01", auction_product="DCL", executed_quantity=10.0, sd=day, sp=2),
        _row(neso_id=2, participant="Alpha Energy", auction_unit="AUNIT01", service_type="Quick Reserve", auction_product="PQR",
             executed_quantity=4.0, sd=day, sp=2),
        _row(neso_id=3, participant="Beta Storage", auction_unit="AUNIT02", auction_product="DCH", executed_quantity=30.0, sd=day, sp=2),
        _row(neso_id=4, participant="Delta Wind", auction_unit="AUNIT04", technology_type="Wind", executed_quantity=99.0, sd=day, sp=1),
    ])
    prof = eac_metrics.daily_volume_profile(conn, day)
    assert prof["periods"] == 48 and prof["total_mw"][:3] == [10.0, 44.0, 0.0]          # the wind unit is not a battery
    assert prof["peak_mw"] == 44.0 and prof["peak_period"] == 2 and prof["periods_with_volume"] == 2
    assert prof["avg_mw"] == pytest.approx((10 + 44) * 0.5 / 24)
    assert [p["participant"] for p in prof["by_participant"]] == ["Beta Storage", "Alpha Energy"]    # ordered by MWh held (15 vs 12)
    people = {p["participant"]: p for p in prof["by_participant"]}
    assert people["Alpha Energy"]["mw"][:3] == [10.0, 14.0, 0.0] and people["Alpha Energy"]["services"] == ["Dynamic Containment", "Quick Reserve"]
    assert people["Alpha Energy"]["mwh"] == pytest.approx(12.0) and people["Alpha Energy"]["peak_mw"] == 14.0
    services = {s["service"]: s for s in prof["by_service"]}
    assert services["Dynamic Containment"]["mw"][:2] == [10.0, 40.0] and services["Dynamic Containment"]["participants"] == 2   # DCL + DCH
    assert services["Quick Reserve"]["mw"][:2] == [0.0, 4.0]
    only_qr = eac_metrics.daily_volume_profile(conn, day, service="qr")
    assert only_qr["total_mw"][:2] == [0.0, 4.0] and [p["participant"] for p in only_qr["by_participant"]] == ["Alpha Energy"]


def test_daily_volume_profile_empty_day_and_clock_change_length(tmp_path):
    conn = connect(tmp_path / "test.db")
    empty = eac_metrics.daily_volume_profile(conn, date(2026, 9, 8))
    assert empty["total_mw"] == [0.0] * 48 and empty["peak_mw"] == 0 and empty["peak_period"] is None and empty["by_participant"] == []
    long_day = date(2026, 10, 25)                                                       # the clocks go back: 50 periods
    upsert_eac_results(conn, [_row(neso_id=50, sd=long_day, sp=50, executed_quantity=8.0)])
    assert len(eac_metrics.daily_volume_profile(conn, long_day)["total_mw"]) == 50

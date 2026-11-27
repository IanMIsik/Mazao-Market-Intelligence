import sys
from datetime import date
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from gbpw import ingest  # noqa: E402
from gbpw.ingest import neso_n2ex  # noqa: E402
from gbpw.storage import connect, series_for_week  # noqa: E402


def _rec(day, period, price):
    return {"Date": day, "Delivery Period": period, "Price": price}


def test_hourly_utc_prices_land_on_both_half_hours_in_winter():
    # GMT: UTC hour == UK hour. 00:00-01:00 UTC is SP1 + SP2 of that UK day.
    rows = neso_n2ex.to_rows([_rec("2026-11-27", "00:00 - 01:00", 100.0)], date(2026, 11, 27), date(2026, 11, 27))
    assert [(r.sd, r.sp, r.value, r.series) for r in rows] == [
        (date(2026, 11, 27), 1, 100.0, "n2ex_da"), (date(2026, 11, 27), 2, 100.0, "n2ex_da"),
    ]


def test_utc_hours_are_shifted_into_the_uk_day_during_bst():
    # BST (UTC+1): 23:00-00:00 UTC on 26 Jul is 00:00-01:00 UK time on 27 Jul -> SP1/SP2 of the 27th, not the 26th.
    recs = [_rec("2026-07-26", "23:00 - 00:00", 80.0), _rec("2026-07-27", "22:00 - 23:00", 90.0)]
    rows = neso_n2ex.to_rows(recs, date(2026, 7, 27), date(2026, 7, 27))
    by_sp = {r.sp: r.value for r in rows}
    assert by_sp[1] == by_sp[2] == 80.0
    assert by_sp[47] == by_sp[48] == 90.0  # 22:00 UTC = 23:00 UK = SP47/48
    assert len(rows) == 4


def test_only_requested_uk_days_are_kept_and_null_prices_leave_a_gap():
    recs = [_rec("2026-11-26", "23:00 - 00:00", 70.0), _rec("2026-11-27", "10:00 - 11:00", None)]
    rows = neso_n2ex.to_rows(recs, date(2026, 11, 27), date(2026, 11, 27))
    assert rows == []  # the 26th's 23:00 hour belongs to the 26th; the null hour is skipped


def test_ingest_n2ex_stores_series_and_logs_each_day(tmp_path, monkeypatch):
    d = date(2026, 11, 27)
    monkeypatch.setattr(neso_n2ex, "_fetch_records", lambda start, end: [_rec("2026-11-27", "00:00 - 01:00", 55.5)])
    conn = connect(tmp_path / "t.db")
    ingest.ingest_n2ex(conn, [d, date(2026, 11, 28)])
    assert series_for_week(conn, "n2ex_da", [d])[(d.isoformat(), 1)] == 55.5
    notes = dict(conn.execute("SELECT sd, note FROM fetch_log WHERE series='n2ex_da'").fetchall())
    assert notes[d.isoformat()] == "ok (2 periods)"
    assert notes["2026-11-28"] == "no prices published yet"


def test_ingest_n2ex_never_raises_on_an_outage(tmp_path, monkeypatch):
    def boom(start, end):
        raise RuntimeError("NESO down")
    monkeypatch.setattr(neso_n2ex, "_fetch_records", boom)
    conn = connect(tmp_path / "t.db")
    ingest.ingest_n2ex(conn, [date(2026, 11, 27)])
    row = conn.execute("SELECT ok, note FROM fetch_log WHERE series='n2ex_da'").fetchone()
    assert row[0] == 0 and "NESO down" in row[1]

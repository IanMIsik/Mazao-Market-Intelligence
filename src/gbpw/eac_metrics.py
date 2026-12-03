"""
Data layer for the EAC half of BESS Analytics -- aggregates over
`eac_results`, parallel to metrics.build_week()'s role for GB Power Weekly.
Pure functions, no web-framework imports; the web layer only composes these.

Real service_type values are Response, Quick Reserve, Slow Reserve, Balancing
Reserve -- kept as 4 real categories rather than the earlier design sketch's
invented 3-bucket Low/High/Reserve framing, since Reserve products have no
Low/High split at all (only Response's auction_product does, via an L/H
suffix: DCL/DCH, DML/DMH, DRL/DRH).

Prices are volume-weighted (SUM(qty*price)/SUM(qty)), not a flat AVG,
consistent with ingest/elexon.py's MID-provider blending -- a single
huge-volume result shouldn't be diluted by many small ones.
"""

from __future__ import annotations

import sqlite3
from datetime import date

from .settlement import periods_in_date

DEFAULT_TECHNOLOGY = "Batteries"

# NESO's own datastore field metadata for this resource (fetched live,
# not assumed) states clearingPrice's unit as "£/MW/h" -- "the cleared
# price per MW per hour". Every stored row is exactly one 30-minute
# settlement period (see ingest/eac.py's expand(), which duplicates the
# same clearing_price/executed_quantity across every period a multi-slot
# delivery block spans, since the rate applies to each period the
# capacity was held). So a single row's revenue contribution is
# executed_quantity * clearing_price * SETTLEMENT_HOURS, not the raw
# product -- omitting this factor would double the true figure.
SETTLEMENT_HOURS = 0.5


# Filter choices for the "Today's EAC revenue" card, keyed by a URL-safe slug. Each maps to the auction_product codes
# it covers -- Dynamic Containment is DCL + DCH, etc. -- so the filter can be finer than service_type (all three
# dynamic services share service_type "Response"). Order here is the order of the buttons on the page.
SERVICE_FILTERS: dict[str, tuple[str, tuple[str, ...]]] = {
    "dc": ("Dynamic Containment", ("DCL", "DCH")),
    "dm": ("Dynamic Moderation", ("DML", "DMH")),
    "dr": ("Dynamic Regulation", ("DRL", "DRH")),
    "qr": ("Quick Reserve", ("PQR", "NQR")),
    "sr": ("Slow Reserve", ("PSR", "NSR")),
    "br": ("Balancing Reserve", ("PBR", "NBR")),
}


def _where_range(
    start: date, end: date, technology_type: str | None, products: tuple[str, ...] | None = None
) -> tuple[str, list]:
    where = ["sd >= ?", "sd <= ?"]
    params: list = [start.isoformat(), end.isoformat()]
    if technology_type is not None:
        where.append("technology_type = ?")
        params.append(technology_type)
    if products:
        where.append(f"auction_product IN ({', '.join('?' * len(products))})")
        params.extend(products)
    return " AND ".join(where), params


def latest_available_date(conn: sqlite3.Connection, technology_type: str | None = DEFAULT_TECHNOLOGY) -> date | None:
    if technology_type is None:
        row = conn.execute("SELECT MAX(sd) FROM eac_results").fetchone()
    else:
        row = conn.execute("SELECT MAX(sd) FROM eac_results WHERE technology_type = ?", (technology_type,)).fetchone()
    return date.fromisoformat(row[0]) if row and row[0] else None


def market_summary(
    conn: sqlite3.Connection, start: date, end: date, technology_type: str | None = DEFAULT_TECHNOLOGY
) -> dict:
    where, params = _where_range(start, end, technology_type)

    by_service_type = [
        {"service_type": r[0], "cleared_mw": r[1] or 0.0, "participants": r[2]}
        for r in conn.execute(
            f"""
            SELECT service_type, SUM(executed_quantity), COUNT(DISTINCT participant)
            FROM eac_results WHERE {where}
            GROUP BY service_type ORDER BY 2 DESC
            """,
            params,
        ).fetchall()
    ]

    response_by_band = [
        {"band": r[0], "cleared_mw": r[1] or 0.0}
        for r in conn.execute(
            f"""
            SELECT
              CASE WHEN auction_product LIKE '%L' THEN 'Low'
                   WHEN auction_product LIKE '%H' THEN 'High'
                   ELSE 'Other' END AS band,
              SUM(executed_quantity)
            FROM eac_results WHERE service_type = 'Response' AND {where}
            GROUP BY band
            """,
            params,
        ).fetchall()
    ]

    participants_active = conn.execute(
        f"SELECT COUNT(DISTINCT participant) FROM eac_results WHERE {where}", params
    ).fetchone()[0]

    return {
        "start": start.isoformat(),
        "end": end.isoformat(),
        "technology_type": technology_type,
        "by_service_type": by_service_type,
        "response_by_band": response_by_band,
        "participants_active": participants_active,
    }


def daily_revenue_by_participant(
    conn: sqlite3.Connection,
    day: date,
    technology_type: str | None = DEFAULT_TECHNOLOGY,
    service: str | None = None,
) -> dict:
    """Total EAC revenue for a single day, by participant -- cleared
    volume x clearing price x settlement-period length (see
    SETTLEMENT_HOURS), not cleared volume alone. Scoped to exactly one day
    (start == end) rather than a range: this backs the "Today's" card,
    independent of the window-driven market_summary()/leaderboard() above.

    Two things a naive reading of this figure gets wrong, both disclosed
    to the caller rather than left implicit:
    - Scoped to `technology_type` (Batteries by default) -- NOT the same
      as NESO's own published market-wide aggregates, which cover every
      technology.
    - clearing_price can be genuinely negative (confirmed live -- a unit
      can pay to provide response), so revenue_gbp per participant can be
      negative; a pie/donut of "share of revenue" can't represent that,
      which is why callers split out non-positive participants before
      charting (see routes_bess.py) rather than clamping or hiding them
      from this function's own output.
    """
    # `service` is a SERVICE_FILTERS key (e.g. "dc"); None / unknown = every service.
    products = SERVICE_FILTERS[service][1] if service in SERVICE_FILTERS else None
    where, params = _where_range(day, day, technology_type, products)
    rows = conn.execute(
        f"""
        SELECT participant, SUM(executed_quantity * clearing_price) AS raw_sum,
               SUM(executed_quantity) AS cleared_mw
        FROM eac_results WHERE {where}
        GROUP BY participant ORDER BY raw_sum DESC
        """,
        params,
    ).fetchall()

    # Capacity procured, not energy delivered: EAC buys availability. A row is one MW figure held for one 30-minute
    # period, so MW x 0.5 h summed over the day is MWh of availability, and dividing by the day's hours gives the
    # average MW held. (Services overlap in time -- a battery can hold Dynamic Containment and Quick Reserve at once --
    # so across services the MWh add up but the average MW is a sum of concurrent holdings.)
    day_hours = periods_in_date(day) * SETTLEMENT_HOURS

    by_participant = []
    total_raw_sum = 0.0
    total_cleared_mw = 0.0
    for p, raw_sum, cleared_mw in rows:
        raw_sum = raw_sum or 0.0
        cleared_mw = cleared_mw or 0.0
        total_raw_sum += raw_sum
        total_cleared_mw += cleared_mw
        by_participant.append({
            "participant": p,
            "revenue_gbp": raw_sum * SETTLEMENT_HOURS,
            "cleared_mw": cleared_mw,
            "procured_mwh": cleared_mw * SETTLEMENT_HOURS,
            "avg_mw": cleared_mw * SETTLEMENT_HOURS / day_hours,
            "avg_clearing_price": (raw_sum / cleared_mw) if cleared_mw else None,
        })

    return {
        "date": day.isoformat(),
        "technology_type": technology_type,
        "service": service if service in SERVICE_FILTERS else None,
        "by_participant": by_participant,
        "total_revenue_gbp": total_raw_sum * SETTLEMENT_HOURS,
        "total_cleared_mw": total_cleared_mw,
        "total_procured_mwh": total_cleared_mw * SETTLEMENT_HOURS,
        "total_avg_mw": total_cleared_mw * SETTLEMENT_HOURS / day_hours,
        "avg_clearing_price": (total_raw_sum / total_cleared_mw) if total_cleared_mw else None,
        "participants_active": len(by_participant),
    }


def service_label(auction_product: str, service_type: str | None = None) -> str:
    """The name a product is sold under: DCL and DCH are both "Dynamic Containment" (SERVICE_FILTERS); a product that is
    not listed there falls back to its service_type, then to the product code."""
    for label, products in SERVICE_FILTERS.values():
        if auction_product in products:
            return label
    return service_type or auction_product


def daily_volume_profile(
    conn: sqlite3.Connection,
    day: date,
    technology_type: str | None = DEFAULT_TECHNOLOGY,
    service: str | None = None,
) -> dict:
    """How much was contracted in each settlement period of one day, and by whom: the shape behind the totals that
    daily_revenue_by_participant() reports. Every figure is MW held in that 30-minute period (the same executed_quantity
    the revenue card sums), so a list of 48 numbers per participant and per service, plus the market total.

    Services overlap in time (a battery can hold Dynamic Containment and Quick Reserve at once), so the market total
    in a period is the sum of concurrent holdings, not the size of one product. `service` is a SERVICE_FILTERS key
    (None / unknown = every service). Participants and services are ordered by MWh held, largest first."""
    products = SERVICE_FILTERS[service][1] if service in SERVICE_FILTERS else None
    where, params = _where_range(day, day, technology_type, products)
    rows = conn.execute(
        f"""
        SELECT sp, participant, auction_product, service_type, SUM(executed_quantity)
        FROM eac_results WHERE {where}
        GROUP BY sp, participant, auction_product, service_type
        """,
        params,
    ).fetchall()

    n = max([periods_in_date(day)] + [r[0] for r in rows if r[0]])
    day_hours = periods_in_date(day) * SETTLEMENT_HOURS
    total = [0.0] * n
    people: dict[str, dict] = {}
    services: dict[str, dict] = {}
    for sp, participant, product, service_type, qty in rows:
        if not sp or not qty:
            continue
        i, label = sp - 1, service_label(product, service_type)
        total[i] += qty
        p = people.setdefault(participant, {"participant": participant, "mw": [0.0] * n, "services": set()})
        p["mw"][i] += qty
        p["services"].add(label)
        s = services.setdefault(label, {"service": label, "mw": [0.0] * n, "participants": set()})
        s["mw"][i] += qty
        s["participants"].add(participant)

    def finish(item: dict, extra: str) -> dict:
        mw = item["mw"]
        item["mwh"] = sum(mw) * SETTLEMENT_HOURS
        item["avg_mw"] = item["mwh"] / day_hours
        item["peak_mw"] = max(mw)
        item[extra] = sorted(item[extra]) if extra == "services" else len(item[extra])
        return item

    by_participant = sorted((finish(p, "services") for p in people.values()), key=lambda r: (-r["mwh"], r["participant"]))
    by_service = sorted((finish(s, "participants") for s in services.values()), key=lambda r: (-r["mwh"], r["service"]))
    peak = max(total)
    return {
        "date": day.isoformat(),
        "technology_type": technology_type,
        "service": service if service in SERVICE_FILTERS else None,
        "periods": n,
        "total_mw": total,
        "peak_mw": peak,
        "peak_period": (total.index(peak) + 1) if peak > 0 else None,
        "avg_mw": sum(total) * SETTLEMENT_HOURS / day_hours,
        "periods_with_volume": sum(1 for v in total if v > 0),
        "by_participant": by_participant,
        "by_service": by_service,
    }


def distribution(
    conn: sqlite3.Connection,
    start: date,
    end: date,
    technology_type: str | None = DEFAULT_TECHNOLOGY,
    n_buckets: int = 8,
) -> dict:
    """Histogram of total executed_quantity (MW) summed per participant over
    the window. n_buckets equal-width bins spanning [0, max].
    """
    where, params = _where_range(start, end, technology_type)
    totals = [
        r[0] or 0.0
        for r in conn.execute(
            f"SELECT SUM(executed_quantity) FROM eac_results WHERE {where} GROUP BY participant", params
        ).fetchall()
    ]

    if not totals:
        return {"buckets": [], "participant_count": 0}

    max_val = max(totals)
    if max_val <= 0:
        return {"buckets": [{"low_mw": 0.0, "high_mw": None, "count": len(totals)}], "participant_count": len(totals)}

    width = max_val / n_buckets
    counts = [0] * n_buckets
    for v in totals:
        idx = min(int(v / width), n_buckets - 1) if width > 0 else 0
        counts[idx] += 1

    buckets = [
        {"low_mw": round(i * width, 2), "high_mw": round((i + 1) * width, 2), "count": counts[i]}
        for i in range(n_buckets)
    ]
    return {"buckets": buckets, "participant_count": len(totals)}


def leaderboard(
    conn: sqlite3.Connection,
    start: date,
    end: date,
    technology_type: str | None = DEFAULT_TECHNOLOGY,
    top_n: int = 8,
) -> list[dict]:
    where, params = _where_range(start, end, technology_type)
    rows = conn.execute(
        f"""
        SELECT participant, SUM(executed_quantity) AS cleared_mw,
               SUM(executed_quantity * clearing_price) AS weighted_price_sum
        FROM eac_results WHERE {where}
        GROUP BY participant ORDER BY cleared_mw DESC LIMIT ?
        """,
        [*params, top_n],
    ).fetchall()
    return [
        {
            "participant": p,
            "cleared_mw": cleared_mw or 0.0,
            "avg_clearing_price": (weighted_sum / cleared_mw) if cleared_mw else None,
        }
        for p, cleared_mw, weighted_sum in rows
    ]


def search_participants(
    conn: sqlite3.Connection, q: str, technology_type: str | None = DEFAULT_TECHNOLOGY, limit: int = 20
) -> list[str]:
    """Distinct participant names matching a case-insensitive substring of q,
    scoped to technology_type. No date filtering -- searches the whole
    known participant list, not just the current window.

    Queries eac_known_units, not eac_results directly -- a few hundred rows
    versus a table that can run into the millions, kept in sync by
    upsert_eac_results(). Called on every debounced keystroke, so this needs
    to stay fast regardless of how much history gets backfilled.
    """
    where = ["participant LIKE ? ESCAPE '\\'"]
    like = "%" + q.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"
    params: list = [like]
    if technology_type is not None:
        where.append("technology_type = ?")
        params.append(technology_type)
    rows = conn.execute(
        f"SELECT DISTINCT participant FROM eac_known_units WHERE {' AND '.join(where)} "
        f"COLLATE NOCASE ORDER BY participant LIMIT ?",
        [*params, limit],
    ).fetchall()
    return [r[0] for r in rows]


def participant_detail(
    conn: sqlite3.Connection,
    participants: list[str],
    start: date,
    end: date,
    technology_type: str | None = DEFAULT_TECHNOLOGY,
) -> dict:
    if not participants:
        return {}
    where, params = _where_range(start, end, technology_type)
    placeholders = ",".join("?" for _ in participants)
    rows = conn.execute(
        f"""
        SELECT participant, service_type, auction_product, auction_unit,
               SUM(executed_quantity) AS cleared_mw,
               SUM(executed_quantity * clearing_price) AS weighted_price_sum
        FROM eac_results
        WHERE participant IN ({placeholders}) AND {where}
        GROUP BY participant, service_type, auction_product, auction_unit
        ORDER BY participant, cleared_mw DESC
        """,
        [*participants, *params],
    ).fetchall()

    out: dict[str, dict] = {p: {"by_service_type": [], "total_cleared_mw": 0.0, "auction_units": set()} for p in participants}
    for participant, service_type, auction_product, auction_unit, cleared_mw, weighted_sum in rows:
        cleared_mw = cleared_mw or 0.0
        entry = out[participant]
        entry["by_service_type"].append(
            {
                "service_type": service_type,
                "auction_product": auction_product,
                "auction_unit": auction_unit,
                "cleared_mw": cleared_mw,
                "avg_clearing_price": (weighted_sum / cleared_mw) if cleared_mw else None,
            }
        )
        entry["total_cleared_mw"] += cleared_mw
        entry["auction_units"].add(auction_unit)

    for entry in out.values():
        entry["auction_units"] = sorted(entry["auction_units"])

    return out

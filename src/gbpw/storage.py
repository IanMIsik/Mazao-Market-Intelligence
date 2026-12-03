"""
SQLite storage for GB Power Weekly. One file, gitignored, at data/gbpw.db.

Schema:
    prices(series, sd, sp, run, value, fetched_at)  PK (series, sd, sp, run)
    fetch_log(series, sd, ok, note, ts)
    reports(week_ending, facts_json, narrative, run_basis, built_at, published)
    eac_results(...)  -- NESO Enduring Auction Capability, see ingest/eac.py
    bm_unit_reference(national_grid_bm_unit, ...)  -- Elexon BM unit metadata,
        refreshed wholesale (not date-scoped); national_grid_bm_unit is the
        same code space as eac_results.auction_unit -- confirmed live -- so
        a battery's EAC auction_unit joins directly to its Elexon BM data.
    bm_cashflows(sd, sp, national_grid_bm_unit, bid_offer, total_cashflow, ...)
        PK (sd, sp, national_grid_bm_unit, bid_offer) -- Elexon EBOCF, real £
        cashflow per BM unit per settlement period. 'bid' and 'offer' are
        genuinely different, independently-nonzero data (confirmed live) and
        both must be fetched and summed for a unit's total BM revenue. This
        is cashflow only -- no accepted-volume (MWh) data; that needs a
        separate ISPSTACK ingest, not built yet. See ingest/elexon_bm.py.
        idx_bm_cashflows_bmu_sd exists because bm_metrics.bm_activity()'s
        join is driven from the (small) battery-unit side, not the date
        range -- confirmed by EXPLAIN QUERY PLAN and measured live: without
        this index that join takes ~2.5s even for a 7-day window; with it,
        ~100ms. A plain sd index alone doesn't help because the query
        planner doesn't choose to use it in this join shape.
    fuelinst_generation(start_time, fuel_type, generation_mw, fetched_at)
        PK (start_time, fuel_type) -- Elexon FUELINST, generation by fuel
        type every 5 minutes, for the Live Market Generation tab. Keyed on
        the real UTC instant, not (sd, sp) -- see fuelinst_metrics.py.
    carbon_intensity(sd, sp, forecast, actual, index_label, fetched_at)
        PK (sd, sp) -- NESO Carbon Intensity API's headline gCO2/kWh
        figure + qualitative band, for the Live Market Generation tab.
        See carbon_intensity_metrics.py.
    carbon_intensity_factors(key, factor, fetched_at)
        PK (key) -- the official gCO2/kWh factor per fuel type/import
        country from /intensity/factors, not date-scoped (only ever one
        current value). Applied to FUELINST's own generation mix to
        compute the Carbon Intensity donut's emissions-weighted %.

Series stored in `prices`:
    day_ahead        -- Elexon Market Index Data, GBP/MWh          (run='NA')
    n2ex_da          -- NESO N2EX GB day-ahead auction price, GBP/MWh, hourly applied to both half-hours (run='NA');
                        GB Power Weekly's headline day-ahead price (see ingest/neso_n2ex.py)
    imbalance         -- Elexon settlement system price, GBP/MWh    (run=<see below>)
    wind              -- wind generation, MW                       (run='NA')
    total_generation  -- generation-type total (excl. interconnectors), MW (run='NA')
    demand            -- Initial National Demand Outturn, MW        (run='NA')

`run` is a real settlement-run identifier only for `imbalance`. Elexon's
convenient system-prices endpoint never tells us which run a figure came
from -- its own docs say it always returns "the latest available settlement
run" -- so we store it under the sentinel run='latest'. Re-ingesting a period
overwrites that row with whatever Elexon currently considers latest, which
is exactly the "metrics take the latest available run per period" behaviour
asked for, within the limits of what this endpoint exposes. See
ingest/elexon.py for the longer note.

Non-imbalance series don't have a run concept; they use the constant 'NA'
so the primary key still applies uniformly.
"""

from __future__ import annotations

import contextvars
import sqlite3
import threading
from collections.abc import Iterable
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

DEFAULT_DB_PATH = Path(__file__).resolve().parents[2] / "data" / "gbpw.db"

NA_RUN = "NA"

SCHEMA = """
CREATE TABLE IF NOT EXISTS prices (
    series      TEXT NOT NULL,
    sd          TEXT NOT NULL,
    sp          INTEGER NOT NULL,
    run         TEXT NOT NULL,
    value       REAL NOT NULL,
    fetched_at  TEXT NOT NULL,
    PRIMARY KEY (series, sd, sp, run)
);

CREATE TABLE IF NOT EXISTS fetch_log (
    series  TEXT NOT NULL,
    sd      TEXT NOT NULL,
    ok      INTEGER NOT NULL,
    note    TEXT,
    ts      TEXT NOT NULL
);
-- latest_fetch_ts() = MAX(ts) runs on every Live Market view and on every 20-second status poll from every open tab.
-- Without this index that is a scan of the whole (append-only) table each time: ~180 ms with 1.5M rows on a fast PC,
-- but ~11 s on the AWS instance (measured 2026-11-27: 920k rows scattered through a 3 GB file on a slow disk), which
-- is what made /live, /live/status, /bess and /forecasts take 11 s or more.
CREATE INDEX IF NOT EXISTS idx_fetch_log_ts ON fetch_log(ts);

CREATE TABLE IF NOT EXISTS reports (
    week_ending  TEXT PRIMARY KEY,
    facts_json   TEXT NOT NULL,
    narrative    TEXT,
    run_basis    TEXT,
    built_at     TEXT NOT NULL,
    published    INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS eac_results (
    neso_id            INTEGER NOT NULL,
    unit_result_id     TEXT,
    service_type       TEXT NOT NULL,
    auction_product    TEXT NOT NULL,
    technology_type    TEXT,
    auction_unit       TEXT NOT NULL,
    participant        TEXT NOT NULL,
    executed_quantity  REAL,
    clearing_price     REAL,
    delivery_start     TEXT NOT NULL,
    delivery_end       TEXT NOT NULL,
    sd                 TEXT NOT NULL,
    sp                 INTEGER NOT NULL,
    post_code          TEXT,
    fetched_at         TEXT NOT NULL,
    PRIMARY KEY (neso_id, sd, sp)
);
CREATE INDEX IF NOT EXISTS idx_eac_sd ON eac_results(sd);
CREATE INDEX IF NOT EXISTS idx_eac_participant ON eac_results(participant);
CREATE INDEX IF NOT EXISTS idx_eac_technology ON eac_results(technology_type);
CREATE INDEX IF NOT EXISTS idx_eac_tech_sd ON eac_results(technology_type, sd);
CREATE INDEX IF NOT EXISTS idx_eac_tech_participant ON eac_results(technology_type, participant);

-- Distinct (technology_type, auction_unit) -> participant, kept in sync by
-- upsert_eac_results(). At a few hundred rows this stays fast regardless of
-- how large eac_results grows -- see eac_metrics.search_participants() and
-- bm_metrics.battery_bm_units(), both of which used to run this lookup
-- against the full multi-million-row eac_results table on every request
-- (measured: ~500ms standalone, and inside bm_activity()'s join the query
-- planner abandoned its indexes entirely and fell back to a full table scan,
-- ~5s). Neither "which units are batteries" nor "known participant names"
-- needs per-settlement-period granularity or a date filter.
CREATE TABLE IF NOT EXISTS eac_known_units (
    technology_type  TEXT NOT NULL,
    auction_unit     TEXT NOT NULL,
    participant      TEXT NOT NULL,
    PRIMARY KEY (technology_type, auction_unit)
);
CREATE INDEX IF NOT EXISTS idx_eac_known_units_participant ON eac_known_units(technology_type, participant);

CREATE TABLE IF NOT EXISTS bm_unit_reference (
    national_grid_bm_unit  TEXT PRIMARY KEY,
    elexon_bm_unit          TEXT,
    lead_party_name          TEXT,
    bm_unit_type              TEXT,
    generation_capacity_mw    REAL,
    fuel_type                 TEXT,
    fetched_at                TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS bm_cashflows (
    sd                      TEXT NOT NULL,
    sp                      INTEGER NOT NULL,
    national_grid_bm_unit   TEXT NOT NULL,
    bid_offer               TEXT NOT NULL,
    total_cashflow          REAL NOT NULL,
    fetched_at               TEXT NOT NULL,
    PRIMARY KEY (sd, sp, national_grid_bm_unit, bid_offer)
);
CREATE INDEX IF NOT EXISTS idx_bm_cashflows_bmu ON bm_cashflows(national_grid_bm_unit);
CREATE INDEX IF NOT EXISTS idx_bm_cashflows_bmu_sd ON bm_cashflows(national_grid_bm_unit, sd);

-- Elexon FUELINST: generation by fuel type, published every 5 minutes --
-- 6x finer than FUELHH's half-hourly `prices` rows, which is the whole
-- point of using it for the Generation tab. Keyed on the real UTC
-- instant (not sd/sp) since a settlement-period key would either throw
-- away 5 of every 6 readings or need a fake sub-period numbering scheme
-- sp was never designed to hold. See web/fuelinst_metrics.py.
CREATE TABLE IF NOT EXISTS fuelinst_generation (
    start_time    TEXT NOT NULL,
    fuel_type     TEXT NOT NULL,
    generation_mw REAL NOT NULL,
    fetched_at    TEXT NOT NULL,
    PRIMARY KEY (start_time, fuel_type)
);
CREATE INDEX IF NOT EXISTS idx_fuelinst_start_time ON fuelinst_generation(start_time);

-- NESO Carbon Intensity API's headline figure -- kept separate from
-- `prices` because it carries a text index label ('low'/'moderate'/...)
-- that column can't hold, and storing NESO's own label verbatim avoids
-- re-deriving the qualitative band from thresholds ourselves.
CREATE TABLE IF NOT EXISTS carbon_intensity (
    sd          TEXT NOT NULL,
    sp          INTEGER NOT NULL,
    forecast    REAL NOT NULL,
    actual      REAL,
    index_label TEXT NOT NULL,
    fetched_at  TEXT NOT NULL,
    PRIMARY KEY (sd, sp)
);

-- The official gCO2/kWh factor per fuel type/import country from
-- /intensity/factors -- essentially static, but re-ingested every cycle
-- like everything else rather than hardcoded, so it always matches
-- whatever NESO currently publishes. `key` is this project's own
-- normalized identifier (a FUELINST fuel type code, "SOLAR", or
-- "IMPORT_<country>") -- see ingest/carbon_intensity.py's
-- FACTOR_KEY_MAP. Not date-scoped: there's only ever one current value
-- per key, and re-ingesting simply overwrites it.
CREATE TABLE IF NOT EXISTS carbon_intensity_factors (
    key        TEXT NOT NULL,
    factor     REAL NOT NULL,
    fetched_at TEXT NOT NULL,
    PRIMARY KEY (key)
);

-- LCCC's CfD Allocation Round "Auction Outcomes" -- one row per project
-- per round (AR1 onward), not a (sd, sp) time series, so this doesn't
-- fit the generic `prices` table the way IMRP does (see ingest/lccc.py
-- vs ingest/cfd_auctions.py). lccc_id is the source's own `_id` -- a
-- safe surrogate key, not a guessed composite of (auction, project_name)
-- which risks collision if a name is ever reused. price_base_year (2012
-- or 2024) is this project's own derived fact, not present in the
-- source data -- see ingest/cfd_auctions.py's PRICE_BASE_YEAR mapping
-- for why, and why it's stored per-row rather than assumed at read time.
CREATE TABLE IF NOT EXISTS cfd_auction_outcomes (
    lccc_id              INTEGER NOT NULL,
    auction              TEXT NOT NULL,
    project_name         TEXT NOT NULL,
    developer            TEXT,
    technology_type      TEXT NOT NULL,
    capacity_mw          REAL,
    strike_price_gbp_mwh REAL NOT NULL,
    price_base_year      INTEGER NOT NULL,
    delivery_year        TEXT,
    region               TEXT,
    publication_date     TEXT,
    fetched_at           TEXT NOT NULL,
    PRIMARY KEY (lccc_id)
);
CREATE INDEX IF NOT EXISTS idx_cfd_auction ON cfd_auction_outcomes(auction);
CREATE INDEX IF NOT EXISTS idx_cfd_technology ON cfd_auction_outcomes(technology_type);

CREATE TABLE IF NOT EXISTS desnz_price_scenarios (
    vintage          TEXT NOT NULL,
    scenario         TEXT NOT NULL,
    year             INTEGER NOT NULL,
    value_gbp_mwh    REAL NOT NULL,
    price_base_year  INTEGER NOT NULL,
    fetched_at       TEXT NOT NULL,
    PRIMARY KEY (vintage, scenario, year)
);

CREATE TABLE IF NOT EXISTS gdp_deflator (
    year         INTEGER NOT NULL,
    vintage      TEXT NOT NULL,
    deflator     REAL NOT NULL,
    is_forecast  INTEGER NOT NULL,
    fetched_at   TEXT NOT NULL,
    PRIMARY KEY (year, vintage)
);

-- Sign-in accounts for the private part of the site (web/auth.py). Created
-- with `gbpw create-user`; passwords are stored only as scrypt hashes.
CREATE TABLE IF NOT EXISTS users (
    email          TEXT PRIMARY KEY,
    password_hash  TEXT NOT NULL,
    created_at     TEXT NOT NULL,
    is_admin       INTEGER NOT NULL DEFAULT 0
);

-- Server-side sign-in sessions (web/auth.py). The cookie holds only a signed random id, so a session
-- can be ended (idle timeout, absolute limit, sign-out, password change, user deleted) on the server.
CREATE TABLE IF NOT EXISTS sessions (
    id         TEXT PRIMARY KEY,
    email      TEXT NOT NULL,
    created    REAL NOT NULL,
    last_seen  REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_sessions_email ON sessions(email);

-- Site usage (web/usage.py), for the owner's /admin/usage page and daily email. `day` is the London date.
-- `visitor` is a keyed hash of IP + browser + day (a different value each day, so it counts a day's
-- visitors but cannot follow anyone across days); `email` is set only when the visitor was signed in.
CREATE TABLE IF NOT EXISTS usage_views (
    id       INTEGER PRIMARY KEY,
    ts       TEXT NOT NULL,
    day      TEXT NOT NULL,
    visitor  TEXT NOT NULL,
    email    TEXT,
    path     TEXT NOT NULL,
    ref      TEXT,
    device   TEXT
);
CREATE INDEX IF NOT EXISTS idx_usage_views_day ON usage_views(day);
-- Time on a page: the browser reports seconds the tab was visible / the visitor was active every 30 s.
CREATE TABLE IF NOT EXISTS usage_pings (
    id         INTEGER PRIMARY KEY,
    ts         TEXT NOT NULL,
    day        TEXT NOT NULL,
    visitor    TEXT NOT NULL,
    email      TEXT,
    path       TEXT NOT NULL,
    visible_s  INTEGER NOT NULL,
    active_s   INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_usage_pings_day ON usage_pings(day);
CREATE TABLE IF NOT EXISTS usage_logins (
    id      INTEGER PRIMARY KEY,
    ts      TEXT NOT NULL,
    day     TEXT NOT NULL,
    email   TEXT,
    ip      TEXT,
    ok      INTEGER NOT NULL,
    reason  TEXT,
    ua      TEXT
);
CREATE INDEX IF NOT EXISTS idx_usage_logins_day ON usage_logins(day);
-- The Portfolio Risk tool (/risk) is served by another container; its sign-in check passes through this
-- app on every request, so the minutes in which a signed-in user made one are a measure of time spent there.
CREATE TABLE IF NOT EXISTS usage_risk_minutes (
    email   TEXT NOT NULL,
    minute  TEXT NOT NULL,
    day     TEXT NOT NULL,
    PRIMARY KEY (email, minute)
);
CREATE TABLE IF NOT EXISTS usage_meta (
    key    TEXT PRIMARY KEY,
    value  TEXT
);
"""


@dataclass(frozen=True)
class PriceRow:
    series: str
    sd: date
    sp: int
    run: str
    value: float


@dataclass(frozen=True)
class EacRow:
    neso_id: int
    unit_result_id: str | None
    service_type: str
    auction_product: str
    technology_type: str | None
    auction_unit: str
    participant: str
    executed_quantity: float | None
    clearing_price: float | None
    delivery_start: str  # local (Europe/London) ISO datetime, naive
    delivery_end: str
    sd: date
    sp: int
    post_code: str | None


@dataclass(frozen=True)
class BmUnitReferenceRow:
    national_grid_bm_unit: str
    elexon_bm_unit: str | None
    lead_party_name: str | None
    bm_unit_type: str | None
    generation_capacity_mw: float | None
    fuel_type: str | None = None


@dataclass(frozen=True)
class BmCashflowRow:
    sd: date
    sp: int
    national_grid_bm_unit: str
    bid_offer: str  # 'bid' | 'offer'
    total_cashflow: float


@dataclass(frozen=True)
class FuelInstRow:
    start_time: datetime  # UTC, timezone-aware
    fuel_type: str
    generation_mw: float


@dataclass(frozen=True)
class CarbonIntensityRow:
    sd: date
    sp: int
    forecast: float
    actual: float | None
    index_label: str


@dataclass(frozen=True)
class CarbonIntensityFactorRow:
    key: str
    factor: float


@dataclass(frozen=True)
class CfdAuctionOutcomeRow:
    lccc_id: int
    auction: str
    project_name: str
    developer: str | None
    technology_type: str
    capacity_mw: float | None
    strike_price_gbp_mwh: float
    price_base_year: int
    delivery_year: str | None
    region: str | None
    publication_date: str | None


@dataclass(frozen=True)
class DesnzPriceScenarioRow:
    vintage: str
    scenario: str
    year: int
    value_gbp_mwh: float
    price_base_year: int


@dataclass(frozen=True)
class GdpDeflatorRow:
    year: int
    vintage: str
    deflator: float
    is_forecast: bool


# Guards the WAL-mode switch + schema creation below, not regular
# reads/writes. Those two are one-time setup per database file and
# collided for real under concurrent first-time connect() calls (the
# *_parallel ingest functions each open their own connection from a
# ThreadPoolExecutor worker) -- confirmed live via a failing test:
# multiple threads racing PRAGMA journal_mode=WAL against a brand-new
# database file raised "database is locked" immediately, not after
# waiting out the busy_timeout below, so the timeout alone didn't cover
# it. A plain in-process lock sidesteps the race entirely rather than
# trying to tune retry/backoff around SQLite's exact locking semantics
# for a mode-changing PRAGMA specifically.
_SETUP_LOCK = threading.Lock()


def connect(db_path: Path | str = DEFAULT_DB_PATH) -> sqlite3.Connection:
    db_path = Path(db_path)
    db_path.parent.mkdir(parents=True, exist_ok=True)
    # timeout=30 (vs sqlite3's 5s default) plus WAL mode: the web app now
    # has a long-running write-heavy request (/gbpw/build, hundreds of
    # commits over several minutes) that can genuinely overlap with normal
    # page loads opening their own connection -- WAL lets those reads
    # proceed without waiting on the writer, and the longer timeout covers
    # the brief windows where two writers really do collide, instead of
    # raising "database is locked".
    #
    # check_same_thread=False: web/deps.py's per-request connection is a
    # sync generator FastAPI dependency, which Starlette runs via anyio's
    # worker threadpool -- confirmed live, the code *before* the yield
    # (opening the connection) and the `finally` block *after* it (closing
    # it) aren't guaranteed to land on the same pooled worker thread, so
    # the default check_same_thread=True raised a real, reproducible
    # "SQLite objects created in a thread can only be used in that same
    # thread" 500 on `conn.close()`. Safe to disable here specifically:
    # each connection is still only ever used by one request at a time
    # (never shared/concurrent), and the WAL mode + busy_timeout above
    # already make this module's actual concurrent-access story safe --
    # this just stops SQLite's own overly strict same-thread bookkeeping
    # from getting in the way of a connection's open and close legitimately
    # happening on two different threads from the same threadpool.
    conn = sqlite3.connect(db_path, timeout=30.0, check_same_thread=False)
    with _SETUP_LOCK:
        conn.execute("PRAGMA journal_mode=WAL")
        conn.executescript(SCHEMA)
        _migrate(conn)
    return conn


def _migrate(conn: sqlite3.Connection) -> None:
    """Column additions to a table that already existed before that
    column was introduced -- CREATE TABLE IF NOT EXISTS in SCHEMA above
    only covers a brand-new database file, not one a prior version of
    this app already created. Guarded by PRAGMA table_info so this is a
    no-op once the column exists, same idempotency as the rest of setup.
    """
    cols = {row[1] for row in conn.execute("PRAGMA table_info(bm_unit_reference)")}
    if "fuel_type" not in cols:
        conn.execute("ALTER TABLE bm_unit_reference ADD COLUMN fuel_type TEXT")
    user_cols = {row[1] for row in conn.execute("PRAGMA table_info(users)")}
    if "is_admin" not in user_cols:
        conn.execute("ALTER TABLE users ADD COLUMN is_admin INTEGER NOT NULL DEFAULT 0")
    conn.commit()


# The three big upserts below (prices, eac_results, bm_cashflows) only
# rewrite a row when its data actually changed. The 5-minute background
# refresh re-fetches whole windows (the full ~180k-row IMRP table, the
# whole Monday..today week, 4 days of EAC/BM) and used to rewrite every
# row every cycle just to bump fetched_at -- tens of MB of WAL + page
# writes per cycle, ~50 GB in 12 days on the live server, enough to
# exhaust a small EBS volume's I/O burst and make every page slow.
# fetched_at therefore means "when this value was last written/changed";
# nothing reads it.
def upsert_prices(conn: sqlite3.Connection, rows: Iterable[PriceRow], fetched_at: datetime | None = None) -> int:
    fetched_at = fetched_at or datetime.now(timezone.utc)
    ts = fetched_at.isoformat()
    data = [(r.series, r.sd.isoformat(), r.sp, r.run, r.value, ts) for r in rows]
    conn.executemany(
        """
        INSERT INTO prices (series, sd, sp, run, value, fetched_at)
        VALUES (?, ?, ?, ?, ?, ?)
        ON CONFLICT (series, sd, sp, run) DO UPDATE SET
            value = excluded.value,
            fetched_at = excluded.fetched_at
        WHERE prices.value IS NOT excluded.value
        """,
        data,
    )
    conn.commit()
    return len(data)


def upsert_eac_results(conn: sqlite3.Connection, rows: Iterable[EacRow], fetched_at: datetime | None = None) -> int:
    fetched_at = fetched_at or datetime.now(timezone.utc)
    ts = fetched_at.isoformat()
    rows = list(rows)  # consumed twice below (raw upsert + known-units derivation)
    data = [
        (
            r.neso_id, r.unit_result_id, r.service_type, r.auction_product, r.technology_type,
            r.auction_unit, r.participant, r.executed_quantity, r.clearing_price,
            r.delivery_start, r.delivery_end, r.sd.isoformat(), r.sp, r.post_code, ts,
        )
        for r in rows
    ]
    conn.executemany(
        """
        INSERT INTO eac_results (
            neso_id, unit_result_id, service_type, auction_product, technology_type,
            auction_unit, participant, executed_quantity, clearing_price,
            delivery_start, delivery_end, sd, sp, post_code, fetched_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT (neso_id, sd, sp) DO UPDATE SET
            unit_result_id = excluded.unit_result_id,
            service_type = excluded.service_type,
            auction_product = excluded.auction_product,
            technology_type = excluded.technology_type,
            auction_unit = excluded.auction_unit,
            participant = excluded.participant,
            executed_quantity = excluded.executed_quantity,
            clearing_price = excluded.clearing_price,
            delivery_start = excluded.delivery_start,
            delivery_end = excluded.delivery_end,
            post_code = excluded.post_code,
            fetched_at = excluded.fetched_at
        WHERE eac_results.executed_quantity IS NOT excluded.executed_quantity
           OR eac_results.clearing_price IS NOT excluded.clearing_price
           OR eac_results.participant IS NOT excluded.participant
           OR eac_results.auction_unit IS NOT excluded.auction_unit
           OR eac_results.technology_type IS NOT excluded.technology_type
        """,
        data,
    )

    known_units = {(r.technology_type, r.auction_unit, r.participant) for r in rows if r.technology_type}
    conn.executemany(
        """
        INSERT INTO eac_known_units (technology_type, auction_unit, participant) VALUES (?, ?, ?)
        ON CONFLICT (technology_type, auction_unit) DO UPDATE SET participant = excluded.participant
        """,
        list(known_units),
    )

    conn.commit()
    return len(data)


def upsert_bm_unit_reference(
    conn: sqlite3.Connection,
    rows: Iterable[BmUnitReferenceRow],
    fetched_at: datetime | None = None,
    overwrite_fuel_type: bool = False,
) -> int:
    """`overwrite_fuel_type=False` (the default, used by the regular live
    reference refresh) preserves whatever fuel_type a unit already has and
    only fills it in when it was NULL -- the live bmunits API's own
    fuelType field is ~81% null and occasionally coarser than the
    spreadsheet-derived value (see ingest/bmu_fuel_types.py), so a routine
    refresh must never silently erase a better answer that was already
    there. `overwrite_fuel_type=True` (used only by the one-off
    "recreate the fuel type list" load) is authoritative and replaces it
    outright -- that command's entire point is to refresh this mapping.
    """
    fetched_at = fetched_at or datetime.now(timezone.utc)
    ts = fetched_at.isoformat()
    data = [
        (r.national_grid_bm_unit, r.elexon_bm_unit, r.lead_party_name, r.bm_unit_type,
         r.generation_capacity_mw, r.fuel_type, ts)
        for r in rows
    ]
    fuel_type_sql = "excluded.fuel_type" if overwrite_fuel_type else "COALESCE(bm_unit_reference.fuel_type, excluded.fuel_type)"
    conn.executemany(
        f"""
        INSERT INTO bm_unit_reference (
            national_grid_bm_unit, elexon_bm_unit, lead_party_name, bm_unit_type,
            generation_capacity_mw, fuel_type, fetched_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT (national_grid_bm_unit) DO UPDATE SET
            elexon_bm_unit = excluded.elexon_bm_unit,
            lead_party_name = excluded.lead_party_name,
            bm_unit_type = excluded.bm_unit_type,
            generation_capacity_mw = excluded.generation_capacity_mw,
            fuel_type = {fuel_type_sql},
            fetched_at = excluded.fetched_at
        """,
        data,
    )
    conn.commit()
    return len(data)


def wind_elexon_units(conn: sqlite3.Connection) -> set[str]:
    """Every elexon_bm_unit currently classified WIND -- the join key
    wind curtailment (ingest/wind_curtailment.py) needs to match against
    ISPSTACK's own `id` field, which is elexon_bm_unit-keyed, not
    national_grid_bm_unit-keyed (confirmed live, same join-key mismatch
    documented for EBOCF/ISPSTACK elsewhere in this project).
    """
    rows = conn.execute(
        "SELECT elexon_bm_unit FROM bm_unit_reference WHERE fuel_type = 'WIND' AND elexon_bm_unit IS NOT NULL"
    ).fetchall()
    return {r[0] for r in rows}


def upsert_bm_cashflows(
    conn: sqlite3.Connection, rows: Iterable[BmCashflowRow], fetched_at: datetime | None = None
) -> int:
    fetched_at = fetched_at or datetime.now(timezone.utc)
    ts = fetched_at.isoformat()
    data = [
        (r.sd.isoformat(), r.sp, r.national_grid_bm_unit, r.bid_offer, r.total_cashflow, ts)
        for r in rows
    ]
    conn.executemany(
        """
        INSERT INTO bm_cashflows (sd, sp, national_grid_bm_unit, bid_offer, total_cashflow, fetched_at)
        VALUES (?, ?, ?, ?, ?, ?)
        ON CONFLICT (sd, sp, national_grid_bm_unit, bid_offer) DO UPDATE SET
            total_cashflow = excluded.total_cashflow,
            fetched_at = excluded.fetched_at
        WHERE bm_cashflows.total_cashflow IS NOT excluded.total_cashflow
        """,
        data,
    )
    conn.commit()
    return len(data)


def upsert_fuelinst(conn: sqlite3.Connection, rows: Iterable[FuelInstRow], fetched_at: datetime | None = None) -> int:
    fetched_at = fetched_at or datetime.now(timezone.utc)
    ts = fetched_at.isoformat()
    data = [(r.start_time.isoformat(), r.fuel_type, r.generation_mw, ts) for r in rows]
    conn.executemany(
        """
        INSERT INTO fuelinst_generation (start_time, fuel_type, generation_mw, fetched_at)
        VALUES (?, ?, ?, ?)
        ON CONFLICT (start_time, fuel_type) DO UPDATE SET
            generation_mw = excluded.generation_mw,
            fetched_at = excluded.fetched_at
        """,
        data,
    )
    conn.commit()
    return len(data)


def upsert_carbon_intensity(conn: sqlite3.Connection, row: CarbonIntensityRow, fetched_at: datetime | None = None) -> None:
    fetched_at = fetched_at or datetime.now(timezone.utc)
    conn.execute(
        """
        INSERT INTO carbon_intensity (sd, sp, forecast, actual, index_label, fetched_at)
        VALUES (?, ?, ?, ?, ?, ?)
        ON CONFLICT (sd, sp) DO UPDATE SET
            forecast = excluded.forecast,
            actual = excluded.actual,
            index_label = excluded.index_label,
            fetched_at = excluded.fetched_at
        """,
        (row.sd.isoformat(), row.sp, row.forecast, row.actual, row.index_label, fetched_at.isoformat()),
    )
    conn.commit()


def upsert_carbon_intensity_factors(
    conn: sqlite3.Connection, rows: Iterable[CarbonIntensityFactorRow], fetched_at: datetime | None = None
) -> int:
    fetched_at = fetched_at or datetime.now(timezone.utc)
    ts = fetched_at.isoformat()
    data = [(r.key, r.factor, ts) for r in rows]
    conn.executemany(
        """
        INSERT INTO carbon_intensity_factors (key, factor, fetched_at)
        VALUES (?, ?, ?)
        ON CONFLICT (key) DO UPDATE SET
            factor = excluded.factor,
            fetched_at = excluded.fetched_at
        """,
        data,
    )
    conn.commit()
    return len(data)


def upsert_cfd_auction_outcomes(
    conn: sqlite3.Connection, rows: Iterable[CfdAuctionOutcomeRow], fetched_at: datetime | None = None
) -> int:
    fetched_at = fetched_at or datetime.now(timezone.utc)
    ts = fetched_at.isoformat()
    data = [
        (
            r.lccc_id, r.auction, r.project_name, r.developer, r.technology_type, r.capacity_mw,
            r.strike_price_gbp_mwh, r.price_base_year, r.delivery_year, r.region, r.publication_date, ts,
        )
        for r in rows
    ]
    conn.executemany(
        """
        INSERT INTO cfd_auction_outcomes (
            lccc_id, auction, project_name, developer, technology_type, capacity_mw,
            strike_price_gbp_mwh, price_base_year, delivery_year, region, publication_date, fetched_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT (lccc_id) DO UPDATE SET
            auction = excluded.auction,
            project_name = excluded.project_name,
            developer = excluded.developer,
            technology_type = excluded.technology_type,
            capacity_mw = excluded.capacity_mw,
            strike_price_gbp_mwh = excluded.strike_price_gbp_mwh,
            price_base_year = excluded.price_base_year,
            delivery_year = excluded.delivery_year,
            region = excluded.region,
            publication_date = excluded.publication_date,
            fetched_at = excluded.fetched_at
        """,
        data,
    )
    conn.commit()
    return len(data)


def upsert_desnz_price_scenarios(
    conn: sqlite3.Connection, rows: Iterable[DesnzPriceScenarioRow], fetched_at: datetime | None = None
) -> int:
    fetched_at = fetched_at or datetime.now(timezone.utc)
    ts = fetched_at.isoformat()
    data = [(r.vintage, r.scenario, r.year, r.value_gbp_mwh, r.price_base_year, ts) for r in rows]
    conn.executemany(
        """
        INSERT INTO desnz_price_scenarios (vintage, scenario, year, value_gbp_mwh, price_base_year, fetched_at)
        VALUES (?, ?, ?, ?, ?, ?)
        ON CONFLICT (vintage, scenario, year) DO UPDATE SET
            value_gbp_mwh = excluded.value_gbp_mwh,
            price_base_year = excluded.price_base_year,
            fetched_at = excluded.fetched_at
        """,
        data,
    )
    conn.commit()
    return len(data)


def upsert_gdp_deflator(
    conn: sqlite3.Connection, rows: Iterable[GdpDeflatorRow], fetched_at: datetime | None = None
) -> int:
    fetched_at = fetched_at or datetime.now(timezone.utc)
    ts = fetched_at.isoformat()
    data = [(r.year, r.vintage, r.deflator, int(r.is_forecast), ts) for r in rows]
    conn.executemany(
        """
        INSERT INTO gdp_deflator (year, vintage, deflator, is_forecast, fetched_at)
        VALUES (?, ?, ?, ?, ?)
        ON CONFLICT (year, vintage) DO UPDATE SET
            deflator = excluded.deflator,
            is_forecast = excluded.is_forecast,
            fetched_at = excluded.fetched_at
        """,
        data,
    )
    conn.commit()
    return len(data)


def latest_fetch_ts(conn: sqlite3.Connection) -> str | None:
    """MAX(ts) across fetch_log -- background_refresh.py's own refresh
    cycle logs every series it touches here, so this single timestamp is
    a reliable "did a refresh cycle just complete" signal for the Live
    Market page's polling endpoint (see web/routes_live.py's /live/status)
    without having to enumerate every series that page depends on.
    """
    row = conn.execute("SELECT MAX(ts) FROM fetch_log").fetchone()
    return row[0] if row else None


FETCH_LOG_KEEP_DAYS = 30


def prune_fetch_log(conn: sqlite3.Connection, keep_days: int = FETCH_LOG_KEEP_DAYS, batch: int = 20_000,
                    now: datetime | None = None) -> int:
    """Delete fetch_log rows older than `keep_days`, at most `batch` per call so one refresh cycle never holds the
    write lock for long (a large backlog clears over several cycles). Returns how many were deleted.

    fetch_log is only an audit trail plus the "did a refresh just land" timestamp; it used to grow without limit
    (one row per series per day-in-window per 5-minute cycle). Nothing reads it beyond the latest rows per series."""
    cutoff = ((now or datetime.now(timezone.utc)) - timedelta(days=keep_days)).isoformat()
    cur = conn.execute(
        "DELETE FROM fetch_log WHERE rowid IN (SELECT rowid FROM fetch_log WHERE ts < ? LIMIT ?)", (cutoff, batch)
    )
    conn.commit()
    return cur.rowcount


def log_fetch(conn: sqlite3.Connection, series: str, sd: date, ok: bool, note: str = "") -> None:
    conn.execute(
        "INSERT INTO fetch_log (series, sd, ok, note, ts) VALUES (?, ?, ?, ?, ?)",
        (series, sd.isoformat(), int(ok), note, datetime.now(timezone.utc).isoformat()),
    )
    conn.commit()


# Walks the distinct `sp` values of one (series, sd) with index seeks (a
# "loose index scan") instead of reading every row. Several forecast series
# keep one row per settlement period *per run* (run = fetch timestamp, a new
# one every 5-minute refresh), so a (series, sd) can hold tens of thousands
# of rows; touching them all made every page slower each day. Cost here is
# ~2 seeks per period no matter how many runs are stored.
_SKIP_SCAN_SPS = """
    WITH RECURSIVE sps(sp) AS (
        SELECT MIN(sp) FROM prices WHERE series = ?1 AND sd = ?2
        UNION ALL
        SELECT (SELECT MIN(sp) FROM prices WHERE series = ?1 AND sd = ?2 AND sp > sps.sp)
        FROM sps WHERE sp IS NOT NULL
    )
"""


def distinct_periods(conn: sqlite3.Connection, series: str, sd: date) -> int:
    """Number of distinct settlement periods stored for (series, sd), across all runs."""
    return conn.execute(
        _SKIP_SCAN_SPS + "SELECT COUNT(*) FROM sps WHERE sp IS NOT NULL", (series, sd.isoformat())
    ).fetchone()[0]


# The Live Market page asks for the same series many times in one render (106 loads for 32 distinct series: each
# interconnector's actual is read 5 times, solar and wind curtailment 6). Inside `series_memo()` a repeat read is
# answered from memory, so a page render reads each series once. Scoped to the block (a context variable), never
# shared between requests, so nothing can go stale.
_SERIES_MEMO: contextvars.ContextVar[dict | None] = contextvars.ContextVar("series_memo", default=None)


@contextmanager
def series_memo():
    token = _SERIES_MEMO.set({})
    try:
        yield
    finally:
        _SERIES_MEMO.reset(token)


def series_for_week(
    conn: sqlite3.Connection, series: str, week_dates: list[date], run: str | None = None
) -> dict[tuple[str, int], float]:
    """(sd_iso, sp) -> value for a series across a set of dates.

    If `run` is None, returns the max-run row per (sd, sp) -- for series with
    only NA_RUN that's a no-op; for `imbalance` there is currently only ever
    one row per period (see module docstring) so this is also a no-op, but
    the query is written to do the right thing if that ever changes.
    """
    memo = _SERIES_MEMO.get()
    key = (series, tuple(d.isoformat() for d in week_dates), run)
    if memo is not None and key in memo:
        return dict(memo[key])  # a copy: callers are free to modify what they get back
    out: dict[tuple[str, int], float] = {}
    for d in week_dates:
        sd = d.isoformat()
        rows = conn.execute(
            _SKIP_SCAN_SPS
            + """
            SELECT sp, (
                SELECT value FROM prices
                WHERE series = ?1 AND sd = ?2 AND sp = sps.sp
                ORDER BY run DESC LIMIT 1
            ) FROM sps WHERE sp IS NOT NULL
            """,
            (series, sd),
        ).fetchall()
        for sp, value in rows:
            out[(sd, sp)] = value
    if memo is not None:
        memo[key] = dict(out)
    return out


# Forecast series store one row per period *per run* (run = publish/fetch
# time), so every refresh cycle appends a fresh copy of the window. The app
# only ever reads the newest run per (sd, sp) (series_for_week), so older
# runs are dead weight -- ~190k rows/day that bloated the database to GBs.
FORECAST_SERIES = (
    "demand_forecast",
    "wind_forecast",
    "solar_forecast",
    "wind_embedded_forecast",
    "demand_forecast_14d",
    "nuclear_forecast_14d",
    "wind_forecast_14d",
)


def prune_superseded_runs(
    conn: sqlite3.Connection,
    series: Iterable[str] = FORECAST_SERIES,
    sd_from: date | None = None,
) -> int:
    """Deletes every forecast row that a later run has replaced for the same
    (series, sd, sp). Lossless for the app: series_for_week() only returns
    the newest run. One commit per (series, sd) keeps the write-ahead log
    small on a big first-time prune. Returns the number of rows deleted.
    """
    deleted = 0
    for name in series:
        query = "SELECT DISTINCT sd FROM prices WHERE series = ?"
        params: list = [name]
        if sd_from is not None:
            query += " AND sd >= ?"
            params.append(sd_from.isoformat())
        for (sd,) in conn.execute(query, params).fetchall():
            cur = conn.execute(
                """
                DELETE FROM prices
                WHERE series = ? AND sd = ?
                AND run < (
                    SELECT MAX(p2.run) FROM prices p2
                    WHERE p2.series = prices.series AND p2.sd = prices.sd AND p2.sp = prices.sp
                )
                """,
                (name, sd),
            )
            conn.commit()
            deleted += cur.rowcount
    return deleted


def upsert_report(
    conn: sqlite3.Connection,
    week_ending: date,
    facts_json: str,
    narrative: str,
    run_basis: str,
    built_at: datetime | None = None,
    published: bool = False,
) -> None:
    built_at = built_at or datetime.now(timezone.utc)
    conn.execute(
        """
        INSERT INTO reports (week_ending, facts_json, narrative, run_basis, built_at, published)
        VALUES (?, ?, ?, ?, ?, ?)
        ON CONFLICT (week_ending) DO UPDATE SET
            facts_json = excluded.facts_json,
            narrative = excluded.narrative,
            run_basis = excluded.run_basis,
            built_at = excluded.built_at,
            published = excluded.published
        """,
        (week_ending.isoformat(), facts_json, narrative, run_basis, built_at.isoformat(), int(published)),
    )
    conn.commit()


def get_report(conn: sqlite3.Connection, week_ending: date) -> dict | None:
    row = conn.execute(
        "SELECT week_ending, facts_json, narrative, run_basis, built_at, published FROM reports WHERE week_ending = ?",
        (week_ending.isoformat(),),
    ).fetchone()
    if row is None:
        return None
    keys = ("week_ending", "facts_json", "narrative", "run_basis", "built_at", "published")
    report = dict(zip(keys, row))
    report["published"] = bool(report["published"])
    return report


def latest_report_week(conn: sqlite3.Connection) -> date | None:
    row = conn.execute("SELECT week_ending FROM reports ORDER BY week_ending DESC LIMIT 1").fetchone()
    return date.fromisoformat(row[0]) if row else None


def list_report_weeks(conn: sqlite3.Connection) -> list[dict]:
    """Every week a report has been built for, most recent first -- backs
    the GB Power Weekly week picker so past weeks are reachable, not just
    whatever latest_report_week() resolves to.
    """
    rows = conn.execute(
        "SELECT week_ending, published FROM reports ORDER BY week_ending DESC"
    ).fetchall()
    return [{"week_ending": date.fromisoformat(w), "published": bool(p)} for w, p in rows]


def mark_published(conn: sqlite3.Connection, week_ending: date, published: bool = True) -> bool:
    """Returns False if no report row exists yet for that week (build it first)."""
    cur = conn.execute(
        "UPDATE reports SET published = ? WHERE week_ending = ?",
        (int(published), week_ending.isoformat()),
    )
    conn.commit()
    return cur.rowcount > 0

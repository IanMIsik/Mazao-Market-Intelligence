"""
Periodic re-ingest for pages that need to look current between explicit
report builds: EAC + BM data for BESS Analytics, and today's core Elexon
series (day-ahead, imbalance, wind, demand) for the Live Market page.

Each page's own meta refresh (see bess_analytics.html, live_market.html)
only shows fresh data if something is actually re-fetching it -- EAC
clears daily, BM cashflow settles continuously, and today's settlement
periods keep clearing all day, so a page left open can go stale within one
session otherwise. A lightweight daemon thread, not a new scheduler
dependency: reuses the same ThreadPoolExecutor-based parallel ingest
functions built for GB Power Weekly's report build, just pointed at a
short trailing window (or, for Live Market, just today) instead of a
whole report's history.
"""

from __future__ import annotations

import logging
import sys
import threading
import time
from datetime import datetime, time as dtime, timedelta, timezone
from pathlib import Path
from typing import IO
from zoneinfo import ZoneInfo

from ..build import build_report, publish_report
from ..ingest import (
    ingest_bm_cashflows_range_parallel,
    ingest_bmu_reference,
    ingest_carbon_intensity,
    ingest_eac_range_parallel,
    ingest_embedded_forecasts,
    ingest_forecast_medium_term,
    ingest_fuelinst,
    ingest_imrp,
    ingest_interconnector_scheduled,
    ingest_week_parallel,
    history_range,
    ingest_wind_curtailment,
)
from ..metrics import IncompleteWeekError
from ..settlement import london_today, most_recent_sunday, periods_in_date
from ..storage import connect, get_report, prune_fetch_log, prune_superseded_runs
from . import alerts, bess_cache, ppa_cache, usage_report

logger = logging.getLogger("gbpw.web.background_refresh")

DEFAULT_INTERVAL_SECONDS = 300  # 5 minutes, per direct request -- matches both pages' own meta refresh
TRAILING_WINDOW_DAYS = 3  # EAC/BM data for the last few days can still be revised
WEEKLY_REPORT_HISTORY_DAYS = 37  # same default as `gbpw run --history-days`
WEEKLY_REPORT_READY_HOUR = 6  # London time on the Monday after the week ends -- same moment the old cron fired
WEEKLY_REPORT_RETRY_SECONDS = 3600  # a failed attempt (incomplete data) re-runs a 37-day ingest, so don't retry every 5 minutes

_weekly_last_attempt: float | None = None
WEEKLY_INGEST_CHUNK_DAYS = 7

# One ingest at a time: the live refresh and the weekly build each fan out into a 16-thread
# pool, and two at once on a small (1 GB) server risks running out of memory. The weekly build
# takes this lock one 7-day chunk at a time, so the live refresh waits at most one chunk.
_ingest_lock = threading.Lock()

# Read by web/alerts.py's watchdog, which emails when the refresh goes quiet. last_ok is when a
# cycle last *finished successfully* (None until the first one); cycle_started is set while one
# is running; last_error is the most recent failure.
refresh_health: dict = {"last_ok": None, "last_error": None, "cycle_started": None}


def _refresh_once(db_path: Path) -> None:
    with _ingest_lock:
        refresh_health["cycle_started"] = datetime.now(timezone.utc)
        try:
            _refresh_body(db_path)
        except Exception as e:  # noqa: BLE001 -- recorded for the alert watchdog, then re-raised to the loop
            refresh_health["last_error"] = f"{type(e).__name__}: {e}"
            refresh_health["cycle_started"] = None
            raise
        refresh_health["last_ok"] = datetime.now(timezone.utc)
        refresh_health["last_error"] = None
        refresh_health["cycle_started"] = None


def _refresh_body(db_path: Path) -> None:
    today = london_today()
    start = today - timedelta(days=TRAILING_WINDOW_DAYS)
    # EAC clears day-ahead -- NESO routinely publishes tomorrow's auction
    # results well before today is over (see routes_bess.py's auction_day
    # toggle), but a range ending at `today` only ever picks up tomorrow's
    # rows as an accident of EFA blocks that start today and run past
    # midnight (see ingest/eac.py's own delivery-block-splitting), never
    # the actual, complete day-ahead auction -- live-confirmed: NESO already
    # had ~9.7k genuine rows across 44 settlement periods for tomorrow while
    # this range only ever fetched ~870 spillover rows across 4. BM
    # cashflow only ever exists for periods that have already settled, so
    # its own range stays capped at `today`.
    eac_end = today + timedelta(days=1)

    conn = connect(db_path)
    try:
        ingest_bmu_reference(conn)
    finally:
        conn.close()
    ingest_eac_range_parallel(db_path, start, eac_end)
    ingest_bm_cashflows_range_parallel(db_path, start, today)
    logger.info("background refresh: re-ingested EAC for %s..%s, BM cashflows for %s..%s", start, eac_end, start, today)

    # Live Market's day-picker (see routes_live.py) shows any day in the
    # current in-progress week, not just today -- re-ingest the whole
    # Monday..today range every cycle, not just [today], so a gap from a
    # missed cycle (a restart, a slow fetch, anything) gets closed
    # retroactively. This used to be [today] only, on the assumption that
    # once a day becomes "yesterday" it's "already-settled data GB Power
    # Weekly's own ingest covers" -- true for *prior* weeks (backfilled by
    # the Monday cron, see deploy/weekly-cron.sh), but never true for the
    # current week's own past days, which GB Power Weekly's ingest hasn't
    # touched yet by definition (the week isn't over). Confirmed live:
    # this was a real, permanent gap, not a hypothetical one -- a day only
    # ever had whatever periods got captured during cycles that ran while
    # it was still "today"; once it rolled over, nothing ever revisited it.
    # Bounded to at most 7 days (Monday..Sunday), so the added network
    # cost this cycle is real but capped, not unbounded.
    monday = today - timedelta(days=today.weekday())
    live_market_days = [monday + timedelta(days=i) for i in range((today - monday).days + 1)]
    ingest_week_parallel(db_path, live_market_days, n2ex=False)
    logger.info(
        "background refresh: re-ingested Live Market fundamentals (incl. solar/forecasts/interconnectors) for %s..%s",
        live_market_days[0], today,
    )

    # Not date-scoped (embedded forecasts, carbon intensity) or
    # Live-Market-only (scheduled interconnector flows) -- see
    # ingest_embedded_forecasts()/ingest_interconnector_scheduled()
    # docstrings for why these aren't folded into
    # ingest_week_parallel()/ingest_day() above.
    conn = connect(db_path)
    try:
        ingest_embedded_forecasts(conn)
        ingest_interconnector_scheduled(conn, today)
        # Must run after ingest_week_parallel() above -- it queries
        # today's already-ingested `wind` periods to know which
        # settlement periods are even worth an ISPSTACK call yet.
        #
        # Unlike the other Live Market series above, this one had the
        # exact same "never revisited once it's yesterday" bug just fixed
        # for ingest_week_parallel() -- confirmed live, wind_curtailed_mw
        # was still stuck at its old partial counts (e.g. 38/48) after
        # that fix, because this call was never widened. But ISPSTACK has
        # no bulk endpoint (one call per settlement period, see
        # ingest_wind_curtailment()'s own docstring), so naively widening
        # this the same way -- unconditionally re-running the whole
        # Monday..today range every 5-minute cycle, forever -- would mean
        # up to 7 days x 48 calls every cycle, most of them for days that
        # are already complete and will never change again. Only backfill
        # a past day that's genuinely still incomplete (checked fresh each
        # cycle, cheap local query, not assumed); today itself is always
        # re-ingested regardless, same as before, since it's expected to
        # be incomplete until the day actually ends.
        for past_day in live_market_days[:-1]:
            distinct_sp = conn.execute(
                "SELECT COUNT(DISTINCT sp) FROM prices WHERE series = 'wind_curtailed_mw' AND sd = ?",
                (past_day.isoformat(),),
            ).fetchone()[0]
            if distinct_sp < periods_in_date(past_day):
                ingest_wind_curtailment(conn, past_day)
        ingest_wind_curtailment(conn, today)
        # FUELINST and the Carbon Intensity API both already publish on
        # the same 5-minute-or-finer cadence as this loop, so no separate
        # scheduling is needed -- they just join the rest of this
        # Live-Market-only block.
        ingest_fuelinst(conn)
        ingest_carbon_intensity(conn)
        # LCCC's IMRP table (PPA Tools' day-ahead price input, see
        # ingest/lccc.py) is only ~90k rows and updates once a day on
        # LCCC's side, so re-fetching the whole thing every 5-minute cycle
        # is more often than the source itself changes -- accepted here
        # rather than adding day-tracking logic, since a full fetch is
        # still just a handful of paginated requests and every write is
        # an idempotent upsert.
        ingest_imrp(conn)
        # Forecasts page (day 1..14 view, not shown on Live Market itself)
        # -- see ingest_forecast_medium_term()'s own docstring for why this
        # is four separate fetches, not folded into the block above.
        ingest_forecast_medium_term(conn, today)
        # Each cycle above appends a new run of every forecast series; drop
        # the runs it just superseded so the table doesn't grow forever.
        # Recent days only -- cheap, since earlier cycles already pruned
        # everything older (`gbpw prune-forecasts` does the one-off backlog).
        prune_superseded_runs(conn, sd_from=today - timedelta(days=TRAILING_WINDOW_DAYS))
        # And the audit log: it is append-only, so without this it grows by thousands of rows a day.
        prune_fetch_log(conn)
    finally:
        conn.close()
    logger.info(
        "background refresh: re-ingested embedded forecasts + scheduled interconnector flows + "
        "wind curtailment + fuelinst + carbon intensity + IMRP + medium-term forecasts for %s", today,
    )


def _weekly_report_once(db_path: Path, now: datetime | None = None) -> None:
    """Builds and publishes the most recently completed week's GB Power
    Weekly report if it isn't published yet -- the in-process replacement
    for the Monday-06:00 host cron (deploy/weekly-cron.sh), which was
    fragile (a `%` in the crontab line silently broke it) and invisible
    from the app. Level-triggered rather than clock-triggered: it asks
    "is last week's report missing?" every cycle, so a server that was
    down on Monday morning catches up on its next start instead of
    skipping the week.
    """
    global _weekly_last_attempt
    now = now or datetime.now(ZoneInfo("Europe/London"))
    week_ending = most_recent_sunday(now.date() - timedelta(days=1))  # last *completed* Sunday
    ready_at = datetime.combine(week_ending + timedelta(days=1), dtime(WEEKLY_REPORT_READY_HOUR), tzinfo=now.tzinfo)
    if now < ready_at:
        return

    conn = connect(db_path)
    try:
        report = get_report(conn, week_ending)
        if report and report["published"]:
            return
        if _weekly_last_attempt is not None and time.monotonic() - _weekly_last_attempt < WEEKLY_REPORT_RETRY_SECONDS:
            return
        _weekly_last_attempt = time.monotonic()

        if report is None:
            logger.info("weekly report: building week ending %s", week_ending)
            days = history_range(week_ending, WEEKLY_REPORT_HISTORY_DAYS)
            for i in range(0, len(days), WEEKLY_INGEST_CHUNK_DAYS):
                with _ingest_lock:
                    ingest_week_parallel(db_path, days[i : i + WEEKLY_INGEST_CHUNK_DAYS])
            out_path = db_path.parent.parent / "out" / f"gbpw-{week_ending.isoformat()}.html"
            try:
                build_report(conn, week_ending, out_path)
            except IncompleteWeekError as e:
                logger.warning("weekly report: week ending %s incomplete, will retry later: %s", week_ending, e)
                return
        if publish_report(conn, week_ending):
            logger.info("weekly report: published week ending %s", week_ending)
    finally:
        conn.close()


# Kept alive for the process's whole lifetime -- closing or garbage-
# collecting the handle releases the OS lock it holds (see
# _try_acquire_singleton_lock()). Only ever meaningfully non-None in one
# process at a time even when several share the same db_path.
_lock_handle: IO[bytes] | None = None


def _try_acquire_singleton_lock(lock_path: Path) -> IO[bytes] | None:
    """An OS-level advisory lock, not a marker *file* whose mere presence
    means "locked" -- the OS releases it automatically the instant the
    holding process exits, crashes, or is killed, so there's never a
    stale lock left behind after an unclean shutdown. That matters here:
    this app is restarted via `docker restart`/systemd, not a lock-aware
    orchestrator that would clean up a leftover marker file itself, and a
    permanently-stuck stale lock would silently stop the refresh loop
    from ever running again in any process.

    Returns the open file handle (caller must keep a reference to it for
    as long as the lock should be held) if this process won the lock, or
    None if another process already holds it.
    """
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    fh = open(lock_path, "wb")
    try:
        if sys.platform == "win32":
            import msvcrt

            msvcrt.locking(fh.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl

            fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        fh.close()
        return None
    return fh


def start_background_refresh(db_path: Path, interval_seconds: int = DEFAULT_INTERVAL_SECONDS) -> threading.Event:
    """Starts a daemon thread that calls _refresh_once() immediately, then
    every interval_seconds after that.

    This used to wait out the first interval before ever refreshing, to
    avoid `gbpw serve --reload` firing a real round of Elexon/NESO/ENTSO-E
    calls on every single code-save restart during development. In
    practice that made a page look stale for a full 30 minutes after
    *every* server start -- including a genuinely fresh `gbpw serve` -- and
    during active development `--reload` restarts the app (and this
    thread) often enough that the 30-minute countdown routinely never
    survives to complete a single cycle, so the background refresh
    effectively never ran. Firing immediately trades a bit of extra API
    traffic during heavy edit-reload cycles for a page that's never stale
    right after startup -- the better trade for this project's actual
    usage pattern. Returns the stop Event so callers (tests, graceful
    shutdown) can end the loop early; daemon=True already means it won't
    block process exit on its own.

    Guarded by an OS-level advisory lock (data/.refresh.lock, next to the
    database) so only one process actually runs this loop when several
    processes share the same db_path -- e.g. `gbpw serve --workers N`, or
    simply starting the server twice by accident against the same file.
    Without this, every such process would run its own copy of the loop:
    N times the Elexon/NESO/ENTSO-E traffic for no benefit, all racing to
    upsert the same rows. A process that loses the race still returns a
    real, already-unused Event, so callers don't need two code paths.
    """
    global _lock_handle
    _lock_handle = _try_acquire_singleton_lock(db_path.parent / ".refresh.lock")
    stop = threading.Event()
    if _lock_handle is None:
        logger.info("background refresh already owned by another process for %s -- skipping in this one", db_path)
        return stop

    def _loop() -> None:
        while True:
            try:
                _refresh_once(db_path)
            except Exception:  # noqa: BLE001 -- a bad refresh cycle must not kill the loop
                logger.exception("background refresh cycle failed, will retry next interval")
            else:
                # New data has landed: build the BESS and PPA pages' default views now, so no visitor waits for it.
                # (Outside the ingest lock; warm() never raises.)
                bess_cache.warm(db_path)
                ppa_cache.warm(db_path)
            if stop.wait(interval_seconds):
                break

    def _weekly_loop() -> None:
        # Its own thread, on purpose: a weekly build runs a 37-day ingest that takes many
        # minutes, and run inline after the refresh it froze Live Market for that long.
        while True:
            try:
                _weekly_report_once(db_path)
            except Exception:  # noqa: BLE001 -- must not kill the loop
                logger.exception("weekly report cycle failed, will retry later")
            if stop.wait(interval_seconds):
                break

    threading.Thread(target=_loop, name="bess-background-refresh", daemon=True).start()
    threading.Thread(target=_weekly_loop, name="weekly-report", daemon=True).start()
    alerts.start_watchdog(db_path, stop, refresh_health)
    usage_report.start_digest(db_path, stop)
    return stop

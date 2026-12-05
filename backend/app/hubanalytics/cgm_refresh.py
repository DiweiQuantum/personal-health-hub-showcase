"""New glucose readings (either source) -> recompute what is stored from glucose, also for late backfill.

Ride analyses and the fueling card are computed when read, so they are always current. Stored from glucose are the
daily glucose columns and, inside it, the weekly review's fueling summary: those are redone for the days of the new
readings (and of any ride whose window, 60 min before to 120 min after, contains one). Weekly and monthly period
tables are left to the full computation.

HealthKit uploads queue the days in their own transaction and the energy worker runs them after its coalescing
window; the Nightscout job calls run() itself after inserting.
"""
from __future__ import annotations

import sqlite3
import time
from contextlib import closing
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Iterable
from zoneinfo import ZoneInfo

from . import l2, weekly_review
from .fueling import POST_S, PRE_S
from .recent import TZ

MAX_AGE_DAYS = 400
MAX_ATTEMPTS = 5
RETRY_S = 300
DDL = ("CREATE TABLE IF NOT EXISTS cgm_refresh_jobs(date_local TEXT PRIMARY KEY, available_at REAL NOT NULL,"
       " generation INTEGER NOT NULL DEFAULT 1, attempts INTEGER NOT NULL DEFAULT 0, last_error TEXT)")


def affected(connection: sqlite3.Connection, times: Iterable[float], today: date) -> tuple[set[date], int]:
    """(days to redo, rides whose window holds one of these readings)."""
    zone = ZoneInfo(TZ)
    moments = sorted({float(t) for t in times if isinstance(t, (int, float)) and not isinstance(t, bool) and 0 < t < 4e9})
    if not moments:
        return set(), 0
    days = {datetime.fromtimestamp(t, zone).date() for t in moments}
    rides = 0
    first = datetime.fromtimestamp(moments[0] - 2 * 86400, zone).date().isoformat()
    last = datetime.fromtimestamp(moments[-1] + 2 * 86400, zone).date().isoformat()
    try:
        rows = connection.execute("SELECT date_local, start_time_utc, duration_s FROM derived_session_features"
                                  " WHERE sport='ride' AND date_local BETWEEN ? AND ?", (first, last)).fetchall()
    except sqlite3.OperationalError:
        rows = []
    for day, start_utc, duration in (tuple(r) for r in rows):
        start = l2._epoch(start_utc)
        if start is None or not duration:
            continue
        if any(start - PRE_S <= t <= start + float(duration) + POST_S for t in moments):
            rides += 1
            days.add(date.fromisoformat(day))
    return {d for d in days if today - timedelta(days=MAX_AGE_DAYS) <= d <= today}, rides


def enqueue(connection: sqlite3.Connection, dates: Iterable[date], coalesce_s: float, now: float | None = None) -> int:
    days = sorted({d.isoformat() for d in dates})
    if not days:
        return 0
    now = time.time() if now is None else now
    deadline = None
    for table, where in (("energy_refresh_jobs", "status='pending'"), ("cgm_refresh_jobs", "attempts=0")):
        try:
            row = connection.execute(f"SELECT min(available_at) FROM {table} WHERE {where} AND available_at>?", (now,)).fetchone()
        except sqlite3.OperationalError:
            continue
        if row[0] is not None:
            deadline = row[0] if deadline is None else min(deadline, row[0])
    due = now + coalesce_s if deadline is None else deadline
    connection.executemany(
        "INSERT INTO cgm_refresh_jobs(date_local,available_at) VALUES (?,?) ON CONFLICT(date_local) DO UPDATE SET"
        " generation=generation+1, attempts=0, last_error=NULL, available_at=CASE WHEN attempts=0 THEN"
        " min(available_at,excluded.available_at) ELSE excluded.available_at END", [(day, due) for day in days])
    return len(days)


def ensure_schema(db_path: str | Path) -> None:
    with closing(sqlite3.connect(db_path, timeout=30)) as connection, connection:
        connection.execute(DDL)


def run(db_path: str | Path, dates: Iterable[date]) -> dict[str, int]:
    """Idempotent. Redo the stored glucose figures of these days and the weekly reviews that already cover them."""
    days = sorted(set(dates))
    if not days:
        return {"days": 0, "weeks": 0}
    with closing(sqlite3.connect(db_path, timeout=30)) as connection:
        connection.execute("PRAGMA busy_timeout=30000")
        updated = l2.refresh_glucose_days(connection, days, TZ)
        weeks = 0
        for monday in sorted({d - timedelta(days=d.weekday()) for d in days}):
            try:
                stored = connection.execute("SELECT 1 FROM weekly_reviews WHERE week_start=?", (monday.isoformat(),)).fetchone()
            except sqlite3.OperationalError:
                stored = None
            if stored:
                weekly_review.build_review(connection, monday)        # keeps the "already sent" mark
                weeks += 1
    return {"days": updated, "weeks": weeks}


def run_due(db_path: str | Path, now: float | None = None) -> bool:
    now = time.time() if now is None else now
    with closing(sqlite3.connect(db_path, timeout=30)) as connection:
        rows = connection.execute("SELECT date_local, generation FROM cgm_refresh_jobs WHERE available_at<=? AND attempts<?"
                                  " ORDER BY date_local", (now, MAX_ATTEMPTS)).fetchall()
    if not rows:
        return False
    try:
        run(db_path, [date.fromisoformat(r[0]) for r in rows])
    except Exception as error:
        with closing(sqlite3.connect(db_path, timeout=30)) as connection, connection:
            connection.executemany(
                "UPDATE cgm_refresh_jobs SET attempts=attempts+1, available_at=?+?*(attempts+1), last_error=?"
                " WHERE date_local=? AND generation=?",
                [(now, RETRY_S, type(error).__name__, day, generation) for day, generation in rows])
        raise
    with closing(sqlite3.connect(db_path, timeout=30)) as connection, connection:
        connection.executemany("DELETE FROM cgm_refresh_jobs WHERE date_local=? AND generation=?", rows)
    return True

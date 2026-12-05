"""Queue for "new sleep / HRV / resting HR arrived": recompute those recent days after an upload.

Rows are written in the upload's own transaction (inside a savepoint, so a failure here never affects the
acknowledgement) and share the energy worker's coalescing deadline. The energy worker runs run_due() in its own
single thread, under the same file lock, after the energy jobs. A failed run is retried later, at most
MAX_ATTEMPTS times. Only the last RECENT_DAYS days are queued; older backfill waits for the full computation.
"""
from __future__ import annotations

import sqlite3
import time
from contextlib import closing
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Callable, Iterable
from zoneinfo import ZoneInfo

from .energy import HK_HRV, HK_SLEEP
from .recent import TZ, refresh_recent

HK_RHR = "HKQuantityTypeIdentifierRestingHeartRate"
HK_BEATS = "HKDataTypeIdentifierHeartbeatSeries"
HEALTH_TYPES = frozenset((HK_SLEEP, HK_HRV, HK_RHR, HK_BEATS))
RECENT_DAYS = 7
MAX_ATTEMPTS = 5
RETRY_S = 300
DDL = ("CREATE TABLE IF NOT EXISTS health_refresh_jobs(date_local TEXT PRIMARY KEY, available_at REAL NOT NULL,"
       " generation INTEGER NOT NULL DEFAULT 1, attempts INTEGER NOT NULL DEFAULT 0, last_error TEXT)")


def affected_dates(body: dict, today: date) -> set[date]:
    typ = body.get("typeID")
    moment = body.get("end" if typ == HK_SLEEP else "start")
    if typ not in HEALTH_TYPES or isinstance(moment, bool) or not isinstance(moment, (int, float)):
        return set()
    try:
        local = datetime.fromtimestamp(moment, ZoneInfo(TZ))
    except (OverflowError, OSError, ValueError):
        return set()
    # a sleep sample belongs to the night's wake day, as in l2.healthkit_daily
    day = (local - timedelta(hours=18)).date() + timedelta(days=1) if typ == HK_SLEEP else local.date()
    days = {day}
    if typ == HK_BEATS:                       # a night series counts for the wake day, a daytime one for its date
        days.add((local - timedelta(hours=18)).date() + timedelta(days=1))
    return {d for d in days if today - timedelta(days=RECENT_DAYS - 1) <= d <= today}


def enqueue(connection: sqlite3.Connection, dates: Iterable[date], coalesce_s: float, now: float | None = None) -> int:
    days = sorted({d.isoformat() for d in dates})
    if not days:
        return 0
    now = time.time() if now is None else now
    deadline = None
    for table, where in (("energy_refresh_jobs", "status='pending'"), ("health_refresh_jobs", "attempts=0")):
        try:
            row = connection.execute(f"SELECT min(available_at) FROM {table} WHERE {where} AND available_at>?", (now,)).fetchone()
        except sqlite3.OperationalError:
            continue
        if row[0] is not None:
            deadline = row[0] if deadline is None else min(deadline, row[0])
    due = now + coalesce_s if deadline is None else deadline
    connection.executemany(
        "INSERT INTO health_refresh_jobs(date_local,available_at) VALUES (?,?) ON CONFLICT(date_local) DO UPDATE SET"
        " available_at=excluded.available_at, generation=generation+1, attempts=0, last_error=NULL",
        [(day, due) for day in days])
    return len(days)


def ensure_schema(db_path: str | Path) -> None:
    with closing(sqlite3.connect(db_path, timeout=30)) as connection, connection:
        connection.execute(DDL)


def run_due(db_path: str | Path, now: float | None = None, compute: Callable = refresh_recent) -> bool:
    """Process every due date in one computation. Raises what compute raises, after recording the retry."""
    now = time.time() if now is None else now
    with closing(sqlite3.connect(db_path, timeout=30)) as connection:
        rows = connection.execute("SELECT date_local, generation FROM health_refresh_jobs WHERE available_at<=? AND attempts<?"
                                  " ORDER BY date_local", (now, MAX_ATTEMPTS)).fetchall()
    if not rows:
        return False
    try:
        compute(db_path, [date.fromisoformat(r[0]) for r in rows], datetime.fromtimestamp(now, timezone.utc)
                .astimezone(ZoneInfo(TZ)).date())
    except Exception as exc:
        with closing(sqlite3.connect(db_path, timeout=30)) as connection, connection:
            connection.executemany(
                "UPDATE health_refresh_jobs SET attempts=attempts+1, available_at=?+?*(attempts+1), last_error=?"
                " WHERE date_local=? AND generation=?",
                [(now, RETRY_S, type(exc).__name__, day, generation) for day, generation in rows])
        raise
    with closing(sqlite3.connect(db_path, timeout=30)) as connection, connection:
        # a newer upload during the computation bumped the generation: keep that row
        connection.executemany("DELETE FROM health_refresh_jobs WHERE date_local=? AND generation=?", rows)
    return True

"""Durable, coalescing HealthKit-to-energy refresh worker."""
from __future__ import annotations

import json
import fcntl
import logging
import sqlite3
import threading
import time
import uuid
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Callable, Iterable
from zoneinfo import ZoneInfo
from contextlib import closing, contextmanager

from .energy import ALGORITHM_VERSION, DEFAULT_TZ, EVIDENCE_LEVEL, HK_SLEEP, SIGNALS, _epoch, _points, build_days, ensure_energy_schema

log = logging.getLogger(__name__)
REFRESH_TYPES = frozenset((*SIGNALS, 'HKWorkoutTypeIdentifier'))

DDL = """
CREATE TABLE IF NOT EXISTS energy_refresh_jobs (
  date_local TEXT PRIMARY KEY, status TEXT NOT NULL DEFAULT 'pending',
  available_at REAL NOT NULL, attempts INTEGER NOT NULL DEFAULT 0,
  last_error TEXT, enqueued_at TEXT NOT NULL, started_at TEXT, finished_at TEXT
);

"""


def ensure_refresh_schema(connection: sqlite3.Connection) -> None:
    connection.executescript(DDL)


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def affected_dates(body: dict, *, tz_name: str = DEFAULT_TZ) -> set[date]:
    """Return only the sample dates used by the energy model."""
    zone = ZoneInfo(tz_name)
    typ = body.get('typeID')
    if typ not in REFRESH_TYPES:
        return set()
    if typ not in (HK_SLEEP, 'HKWorkoutTypeIdentifier'):
        return {d for t, value in _points(body) if (25 <= value <= 230 if SIGNALS[typ] == 'hr' else value >= 0)
                if (d := datetime.fromtimestamp(t, zone).date()) not in (date.min, date.max)}
    lo, hi = _epoch(body.get('start')), _epoch(body.get('end'))
    if lo is None or hi is None or lo >= hi:
        return set()
    day = datetime.fromtimestamp(lo, zone).date()
    last = datetime.fromtimestamp(hi, zone).date()
    # Fail closed on malformed multi-year intervals rather than enqueueing an unbounded backfill.
    if (last - day).days > 31:
        return set()
    return {d for n in range((last-day).days + 1) if (d := day + timedelta(days=n)) not in (date.min, date.max)
            and datetime.combine(d, datetime.min.time(), zone).timestamp() < hi}


class EnergyRefreshWorker:
    """One non-reentrant worker backed by a separate SQLite connection."""

    def __init__(self, db_path: str | Path, *, coalesce_seconds: float = 60.0,
                 compute: Callable[[sqlite3.Connection, date, date], object] | None = None):
        self.db_path = str(Path(db_path).resolve())
        self.coalesce_seconds = coalesce_seconds
        self._compute = compute
        self.followup: Callable | None = None          # followup(db_path, now) -> bool, see health_refresh
        self._wake = threading.Event()
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._init()

    def _connect(self) -> sqlite3.Connection:
        connection = sqlite3.connect(self.db_path, timeout=30)
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA busy_timeout=30000")
        connection.execute("PRAGMA foreign_keys=ON")
        return connection

    def _init(self) -> None:
        with closing(self._connect()) as connection:
            ensure_refresh_schema(connection)

    def start(self) -> None:
        if self._thread and self._thread.is_alive():
            return
        self._stop.clear()
        self._thread = threading.Thread(target=self._loop, name="phh-energy-refresh", daemon=True)
        self._thread.start()

    def stop(self, timeout: float = 5.0) -> None:
        self._stop.set()
        self._wake.set()
        if self._thread:
            self._thread.join(timeout)

    @contextmanager
    def _write(self):
        with closing(self._connect()) as connection, connection:
            yield connection

    def enqueue(self, dates: Iterable[date], *, now: float | None = None, connection=None) -> int:
        days = sorted({d.isoformat() if isinstance(d, date) else str(d) for d in dates})
        if not days:
            return 0
        now = time.time() if now is None else now
        stamp = _utc_now()
        if connection is None:
            with self._write() as db:
                db.execute('BEGIN IMMEDIATE')
                return self.enqueue(dates=days, now=now, connection=db)
        deadline = connection.execute("SELECT min(available_at) FROM energy_refresh_jobs WHERE status='pending' AND available_at>?", (now,)).fetchone()[0]
        due = deadline if deadline is not None else now + self.coalesce_seconds
        connection.executemany(
            """INSERT INTO energy_refresh_jobs(date_local,status,available_at,enqueued_at)
               VALUES(?, 'pending', ?, ?)
               ON CONFLICT(date_local) DO UPDATE SET status='pending',
                 available_at=CASE WHEN status='pending' THEN min(available_at,excluded.available_at)
                                   ELSE excluded.available_at END, last_error=NULL""",
            [(day, due, stamp) for day in days])
        self._wake.set()
        return len(days)

    def run_once(self, *, now: float | None = None) -> bool:
        """Claim and process at most one date; useful for deterministic synthetic tests."""
        with open(f'{self.db_path}.energy-refresh.lock', 'a') as lock:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                return False
            return self._run_locked(now=now)

    def _run_locked(self, *, now=None) -> bool:
        now = time.time() if now is None else now
        with self._write() as connection:
            if not connection.execute("SELECT 1 FROM energy_refresh_jobs WHERE status='running' OR (status='pending' AND available_at<=?) LIMIT 1", (now,)).fetchone():
                return False
            connection.execute('BEGIN IMMEDIATE')
            row = connection.execute(
                "SELECT date_local FROM energy_refresh_jobs WHERE status='running' OR (status='pending' AND available_at<=?) ORDER BY available_at,date_local LIMIT 1", (now,)
            ).fetchone()
            if not row:
                return False
            day = row["date_local"]
            connection.execute("UPDATE energy_refresh_jobs SET status='running',attempts=attempts+1,started_at=? WHERE date_local=?",
                               (_utc_now(), day))
        started = time.perf_counter()
        try:
            with self._write() as compute_connection:
                compute_connection.execute('BEGIN')
                parsed = date.fromisoformat(day)
                if self._compute is not None:
                    self._compute(compute_connection, parsed, parsed)
                    payload = None
                else:
                    payload = next(build_days(compute_connection, parsed, parsed))
            with self._write() as connection:
                connection.execute('BEGIN IMMEDIATE')
                claimed = connection.execute("UPDATE energy_refresh_jobs SET status='done',finished_at=?,last_error=NULL WHERE date_local=? AND status='running'", (_utc_now(), day)).rowcount
                if claimed and payload is not None:
                    ensure_energy_schema(connection)
                    payload['revision'] = uuid.uuid4().hex
                    connection.execute('INSERT OR REPLACE INTO derived_daily_energy VALUES (?,?,?,?,?,?)',
                                       (day, DEFAULT_TZ, ALGORITHM_VERSION, json.dumps(payload, allow_nan=False), EVIDENCE_LEVEL, _utc_now()))
            if claimed:
                log.info('HealthKit energy refresh completed in %.3f s', time.perf_counter() - started)
        except Exception as exc:
            log.warning('HealthKit energy refresh failed: %s', type(exc).__name__)
            with self._write() as connection:
                connection.execute("UPDATE energy_refresh_jobs SET status='failed',last_error=?,finished_at=? WHERE date_local=? AND status='running'",
                                   (type(exc).__name__, _utc_now(), day))
            return False
        return True

    def run_followup(self, *, now: float | None = None) -> bool:
        """Run the follow-up queue in the same coalescing window, never concurrently with an energy job."""
        if self.followup is None:
            return False
        with open(f'{self.db_path}.energy-refresh.lock', 'a') as lock:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                return False
            try:
                return bool(self.followup(self.db_path, now))
            except Exception as exc:
                log.warning('HealthKit follow-up refresh failed: %s', type(exc).__name__)
                return False

    def _loop(self) -> None:
        while not self._stop.is_set():
            try:
                while not self._stop.is_set() and self.run_once():
                    pass
                if not self._stop.is_set():
                    self.run_followup()
            except Exception as exc:
                log.warning('HealthKit energy worker unavailable: %s', type(exc).__name__)
            self._wake.wait(1)
            self._wake.clear()


def sync_status(connection: sqlite3.Connection, day: date) -> dict[str, object]:
    def read(query, args):
        try:
            return connection.execute(query, args).fetchone()
        except sqlite3.OperationalError as exc:
            if 'no such table' not in str(exc):
                raise
            return None
    revision = read("SELECT json_extract(payload_json,'$.revision') FROM derived_daily_energy WHERE date_local=? AND timezone=? AND algorithm_version=?",
                    (day.isoformat(), DEFAULT_TZ, ALGORITHM_VERSION))
    pending = read("SELECT 1 FROM energy_refresh_jobs WHERE date_local=? AND status IN ('pending','running')", (day.isoformat(),))
    return {"revision": revision[0] if revision else None, "pending": bool(pending)}

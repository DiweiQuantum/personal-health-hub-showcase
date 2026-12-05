"""Recompute the daily health rows and scores of a few recent days, without rebuilding history.

A full l2 computation reads every raw sample (about 90 s on 1.9 million rows). Here the L2 code itself runs,
unchanged, against temporary shadows on a private connection:
  input   a TEMP copy of only the raw samples that start no earlier than LOOKBACK_DAYS before the first target
          day (so the 7-night sleep regularity window is complete)
  output  a TEMP derived_daily_health; only the target days are then copied into the real table
and scores, alerts and unpushed training drafts are refreshed for them. The long read takes no write lock, so
uploads are not blocked. Load rows for days after the last full computation are carried forward with zero load
(a new activity triggers the full computation, which replaces them). Baseline and weekly tables are left to the
full computation.
"""
from __future__ import annotations

import math
import sqlite3
from contextlib import closing
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Iterable
from zoneinfo import ZoneInfo

from . import hrv_beats, l2
from .alerts import build_alerts
from .scores import build_scores
from .training_plan import save_drafts

LOOKBACK_DAYS = 10
MAX_CARRY_DAYS = 14
TZ = "Asia/Singapore"          # the zone compute_l2 uses


def raw_types() -> list[str]:
    return [*l2.HK_MEAN, *l2.HK_SUM, *l2.HK_LAST, l2.HK_GLUCOSE, l2.HK_SLEEP, l2.HK_HR]


def _shadow_raw(connection: sqlite3.Connection, first: date) -> int:
    since = datetime.combine(first - timedelta(days=LOOKBACK_DAYS), datetime.min.time(), ZoneInfo(TZ))
    schema = connection.execute("SELECT sql FROM main.sqlite_master WHERE name='healthkit_raw_samples'").fetchone()[0]
    connection.execute(schema.replace("CREATE TABLE", "CREATE TEMP TABLE", 1))
    types = raw_types()
    marks = ",".join("?" * len(types))
    columns = ", ".join(r[1] for r in connection.execute("PRAGMA main.table_info(healthkit_raw_samples)"))
    # a sample cannot be uploaded before it starts, so ingested_at narrows the rows whose JSON must be read
    connection.execute(
        f"INSERT INTO temp.healthkit_raw_samples(rowid, {columns}) SELECT rowid, {columns} FROM main.healthkit_raw_samples"
        f" WHERE (type, uuid) IN (SELECT type, uuid FROM main.healthkit_raw_samples WHERE type IN ({marks}) AND part=0"
        " AND ingested_at>=? AND json_extract(body_json,'$.start')>=?)",
        (*types, (since - timedelta(days=1)).astimezone(timezone.utc).strftime("%Y-%m-%d %H:%M:%S"), since.timestamp()))
    view = connection.execute("SELECT sql FROM main.sqlite_master WHERE name='healthkit_raw_complete_snapshots'").fetchone()[0]
    view = view.replace("CREATE VIEW", "CREATE TEMP VIEW", 1).replace("healthkit_raw_tombstones", "main.healthkit_raw_tombstones")
    connection.execute(view)
    return connection.execute("SELECT count(*) FROM temp.healthkit_raw_samples").fetchone()[0]


def carry_load(connection: sqlite3.Connection, today: date, computed_at: str) -> int:
    """Zero-load rows from the day after the newest one up to today (same recursion as core.ewma_load)."""
    row = connection.execute("SELECT date_local, ctl, atl, algorithm_version, params_hash FROM derived_daily_load"
                             " ORDER BY date_local DESC LIMIT 1").fetchone()
    if not row:
        return 0
    last, ctl, atl, algorithm, params = date.fromisoformat(row[0]), row[1], row[2], row[3], row[4]
    if not 0 < (today - last).days <= MAX_CARRY_DAYS:
        return 0
    added = 0
    while last < today:
        last += timedelta(days=1)
        tsb = ctl - atl
        ctl -= ctl * (1 - math.exp(-1 / 42.0))
        atl -= atl * (1 - math.exp(-1 / 7.0))
        connection.execute("INSERT OR IGNORE INTO derived_daily_load(date_local,sessions,sessions_with_load,trimp,ctl,atl,"
                           "tsb,algorithm_version,params_hash,computed_at) VALUES (?,0,0,0,?,?,?,?,?,?)",
                           (last.isoformat(), ctl, atl, tsb, algorithm, params, computed_at))
        added += 1
    return added


def refresh_recent(db_path: str | Path, dates: Iterable[date], today: date) -> dict[str, int]:
    targets = sorted({d for d in dates if d <= today})
    if not targets:
        return {"days": 0}
    stamp = datetime.now(timezone.utc).isoformat()
    with closing(sqlite3.connect(db_path, timeout=30)) as connection:
        hrv_beats.refresh(connection, targets)           # its own tables; a day without series has no row
    with closing(sqlite3.connect(db_path, timeout=30, isolation_level=None)) as connection:
        connection.execute("PRAGMA busy_timeout=30000")
        connection.execute("BEGIN IMMEDIATE")
        carried = carry_load(connection, today, stamp)
        connection.execute("COMMIT")

        connection.execute("BEGIN")                      # reads main, writes only temp tables
        samples = _shadow_raw(connection, targets[0])
        if not samples:
            connection.execute("ROLLBACK")
            return {"days": 0, "samples": 0, "load_days_carried": carried}
        schema = connection.execute("SELECT sql FROM main.sqlite_master WHERE name='derived_daily_health'").fetchone()[0]
        connection.execute(schema.replace("CREATE TABLE", "CREATE TEMP TABLE", 1))
        _, _, built = l2.build_daily(connection, today, TZ, stamp)
        if not built["healthkit_days"]:
            raise RuntimeError("recent_window_unreadable")     # never replace real rows with empty ones
        connection.execute("COMMIT")

        connection.execute("BEGIN IMMEDIATE")
        written = 0
        for day in targets:
            if connection.execute("SELECT 1 FROM temp.derived_daily_health WHERE date_local=?", (day.isoformat(),)).fetchone():
                connection.execute("DELETE FROM main.derived_daily_health WHERE date_local=?", (day.isoformat(),))
                connection.execute("INSERT INTO main.derived_daily_health SELECT * FROM temp.derived_daily_health"
                                   " WHERE date_local=?", (day.isoformat(),))
                written += 1
        connection.execute("DROP TABLE temp.derived_daily_health")
        build_scores(connection, targets[-1], stamp, days=(targets[-1] - targets[0]).days + 1)
        connection.execute("COMMIT")
    with closing(sqlite3.connect(db_path, timeout=30)) as connection:
        build_alerts(connection, today, days=(today - targets[0]).days + 1)
        save_drafts(connection, today)                   # pushed days are never overwritten
    return {"days": written, "samples": samples, "load_days_carried": carried}

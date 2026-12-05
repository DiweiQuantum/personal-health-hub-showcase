"""Batch job: compute derived analytics tables from the hub database.

Writes (replacing previous contents, one transaction):
  derived_daily_load      one row per day: sessions, TRIMP, CTL, ATL, TSB
  derived_daily_baseline  one row per metric and day: robust baseline position
  derived_runs            one row per run: algorithm versions, parameters, summary

The derived tables are additive (CREATE TABLE IF NOT EXISTS) and are not part of the
numbered schema migrations; dropping them loses nothing that cannot be recomputed.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import sqlite3
from collections import defaultdict
from contextlib import closing
from datetime import date, datetime, timezone, timedelta
from pathlib import Path
from typing import Any

from . import hrv_beats
from ..reconcile import canonical_activities, merge_duplicate_groups
from .hk_workouts import extra_trimp, healthkit_extra_sessions
from .core import (BASELINE_ALGORITHM, LOAD_ALGORITHM, banister_trimp, ewma_load, pearson,
                   percentile, robust_baseline)

# metric identity: (metric_name, source_system, unit-as-stored). Sources are never pooled.
BASELINE_METRICS = [
    ("restingHR", "intervals_icu"),
    ("hrvSDNN", "intervals_icu"),
    ("sleepSecs", "intervals_icu"),
]

DDL = """
CREATE TABLE IF NOT EXISTS derived_daily_load(
  date_local TEXT PRIMARY KEY, sessions INTEGER NOT NULL, sessions_with_load INTEGER NOT NULL,
  trimp REAL NOT NULL, ctl REAL NOT NULL, atl REAL NOT NULL, tsb REAL NOT NULL,
  algorithm_version TEXT NOT NULL, params_hash TEXT NOT NULL, computed_at TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS derived_daily_baseline(
  metric TEXT NOT NULL, source_system TEXT NOT NULL, date_local TEXT NOT NULL, value REAL NOT NULL,
  rolling7_mean_ln REAL, baseline_median_ln REAL, baseline_mad_ln REAL, baseline_n INTEGER NOT NULL,
  recent_n INTEGER NOT NULL, z7 REAL, state TEXT NOT NULL,
  algorithm_version TEXT NOT NULL, params_hash TEXT NOT NULL, computed_at TEXT NOT NULL,
  PRIMARY KEY(metric, source_system, date_local));
CREATE TABLE IF NOT EXISTS derived_runs(
  id INTEGER PRIMARY KEY, job TEXT NOT NULL, computed_at TEXT NOT NULL,
  params_json TEXT NOT NULL, summary_json TEXT NOT NULL);
"""


def _hash(params: dict[str, Any]) -> str:
    return hashlib.sha256(json.dumps(params, sort_keys=True).encode()).hexdigest()[:16]


def ensure_tables(connection: sqlite3.Connection) -> None:
    for statement in DDL.strip().split(";"):
        if statement.strip():
            connection.execute(statement)


def _wellness(connection: sqlite3.Connection, metric: str, source: str) -> dict[date, float]:
    out = {}
    for day, value in connection.execute(
            "SELECT date_local, value FROM wellness_daily WHERE metric_name=? AND source_system=? AND value IS NOT NULL",
            (metric, source)):
        try:
            out[date.fromisoformat(str(day)[:10])] = float(value)
        except (TypeError, ValueError):
            continue
    return out


def hr_parameters(connection: sqlite3.Connection, sessions: list[dict[str, Any]], *, through: date | None = None) -> dict[str, Any]:
    """HRrest = median resting HR on record; HRmax = 99th percentile of session max HR."""
    resting = [v for d, v in _wellness(connection, "restingHR", "intervals_icu").items() if through is None or d <= through]
    maxima = [s["max_hr_bpm"] for s in sessions if s.get("max_hr_bpm") and 100 <= s["max_hr_bpm"] <= 230
              and (through is None or (s.get("date_local") and date.fromisoformat(s["date_local"]) <= through))]
    params: dict[str, Any] = {"k": 1.92, "k_basis": "published_male_coefficient_assumed",
                              "hr_rest_basis": "median_restingHR_intervals_icu", "hr_max_basis": "p99_session_max_hr"}
    params["hr_rest"] = round(percentile(resting, 0.5), 1) if len(resting) >= 14 else None
    params["hr_max"] = round(percentile(maxima, 0.99), 1) if len(maxima) >= 20 else None
    params["hr_rest_n"], params["hr_max_n"] = len(resting), len(maxima)
    return params


def compute(connection: sqlite3.Connection, today: date | None = None, *, enable_candidates: bool | None = None) -> dict[str, Any]:
    import os
    if enable_candidates is None:
        enable_candidates = os.environ.get("PERSONAL_HEALTH_HUB_ENABLE_ANALYTICS_CANDIDATES", "").lower() in {"1", "true", "yes"}
    today = today or datetime.now(timezone.utc).date()
    computed_at = datetime.now(timezone.utc).isoformat()
    # raw heartbeat series of the last 90 days (a late upload of older ones is picked up here)
    hrv_beats.refresh(connection, [today - timedelta(days=i) for i in range(90)])
    merged = merge_duplicate_groups(connection)  # rule v4; idempotent, own transactions
    sessions = [s for s in canonical_activities(connection) if s["date_local"] and "no_duration" not in s["flags"]]
    sessions = [s for s in sessions if date.fromisoformat(s["date_local"]) <= today]
    params = hr_parameters(connection, sessions)
    load_params = {**params, "ctl_tau": 42, "atl_tau": 7, "algorithm": LOAD_ALGORITHM}
    load_hash = _hash(load_params)

    daily_load: dict[date, float] = defaultdict(float)
    daily_sessions: dict[date, int] = defaultdict(int)
    daily_with_load: dict[date, int] = defaultdict(int)
    for s in sessions:
        day = date.fromisoformat(s["date_local"])
        daily_sessions[day] += 1
        trimp = banister_trimp(s.get("duration_s"), s.get("average_hr_bpm"), params["hr_rest"], params["hr_max"], params["k"])
        if trimp is not None:
            daily_load[day] += trimp
            daily_with_load[day] += 1

    extras = healthkit_extra_sessions(connection, sessions, today)
    for extra in extras:
        day = date.fromisoformat(extra["date_local"])
        daily_sessions[day] += 1
        trimp = extra_trimp(extra, params)
        if trimp is not None:
            daily_load[day] += trimp
            daily_with_load[day] += 1

    base_params = {"window": 28, "recent": 7, "min_baseline": 14, "min_recent": 4, "algorithm": BASELINE_ALGORITHM}
    base_hash = _hash(base_params)
    summary: dict[str, Any] = {"sessions": len(sessions), "sessions_with_load": sum(daily_with_load.values()),
                               "healthkit_workouts_added": len(extras)}

    connection.row_factory = None
    with connection:
        ensure_tables(connection)
        connection.execute("DELETE FROM derived_daily_load")
        if sessions:
            start = min([date.fromisoformat(s["date_local"]) for s in sessions] + [date.fromisoformat(e["date_local"]) for e in extras])
            rows = ewma_load(daily_load, start, today)
            connection.executemany(
                "INSERT INTO derived_daily_load VALUES (?,?,?,?,?,?,?,?,?,?)",
                [(r["date"].isoformat(), daily_sessions.get(r["date"], 0), daily_with_load.get(r["date"], 0),
                  r["load"], r["ctl"], r["atl"], r["tsb"], LOAD_ALGORITHM, load_hash, computed_at) for r in rows])
            summary["load_days"] = len(rows)
            summary["last_session_date"] = max(s["date_local"] for s in sessions)
            # Validation against intervals.icu's own CTL over the overlap (correlation only; scales differ).
            ours = {r["date"].isoformat(): r["ctl"] for r in rows}
            theirs = {str(d)[:10]: v for d, v in connection.execute(
                "SELECT date_local, value FROM fitness_daily WHERE metric_name='ctl' AND source_system='intervals_icu'")}
            overlap = sorted(set(ours) & set(theirs))
            summary["ctl_vs_intervals_icu"] = {
                "days": len(overlap),
                "pearson_r": None if not overlap else round(pearson([ours[d] for d in overlap], [theirs[d] for d in overlap]) or 0, 3),
            }
        connection.execute("DELETE FROM derived_daily_baseline")
        for metric, source in BASELINE_METRICS:
            rows = robust_baseline(_wellness(connection, metric, source), **{k: v for k, v in base_params.items() if k != "algorithm"})
            connection.executemany(
                "INSERT INTO derived_daily_baseline VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                [(metric, source, r["date"].isoformat(), r["value"], r["rolling7_mean_ln"], r["baseline_median_ln"],
                  r["baseline_mad_ln"], r["baseline_n"], r["recent_n"], r["z7"], r["state"],
                  BASELINE_ALGORITHM, base_hash, computed_at) for r in rows])
            summary[f"baseline_{metric}_days"] = len(rows)
            summary[f"baseline_{metric}_assessed"] = sum(r["state"] != "insufficient_data" for r in rows)
        connection.execute("INSERT INTO derived_runs(job, computed_at, params_json, summary_json) VALUES (?,?,?,?)",
                           ("hubanalytics", computed_at,
                            json.dumps({"load": load_params, "baseline": base_params}, sort_keys=True),
                            json.dumps(summary, sort_keys=True)))
        connection.execute("DELETE FROM derived_runs WHERE id NOT IN (SELECT id FROM derived_runs ORDER BY id DESC LIMIT 200)")
    # L2 derived layer (separate transaction; an L2 failure never undoes the load/baseline tables)
    from .l2 import compute_l2
    try:
        summary["l2"] = compute_l2(connection, load_params, today=today, enable_candidates=enable_candidates)
        summary["duplicate_groups_merged"] = merged["groups_removed"]
    except Exception as error:  # reported in the run summary, not raised
        summary["l2_error"] = type(error).__name__
    return {"params": load_params, "summary": summary}


def main(argv: list[str] | None = None) -> int:
    """Explicit P1/P2 writer; use an initialized hub after normal ingest/reconciliation."""
    from ..db import REQUIRED_V4_TABLES, SUPPORTED_SCHEMA_VERSIONS
    from .energy import recompute_energy
    from .routes import configured_mask_m, rebuild_routes

    def local_day(raw: str) -> date:
        try:
            day = date.fromisoformat(raw)
            if day.isoformat() == raw and date.min < day < date.max:
                return day
        except ValueError:
            pass
        raise argparse.ArgumentTypeError("expected YYYY-MM-DD within supported bounds")

    parser = argparse.ArgumentParser(description=main.__doc__)
    parser.add_argument("--db", type=Path, required=True, help="existing initialized hub SQLite file")
    parser.add_argument("--only", choices=("energy", "routes"), help="rebuild one layer instead of both")
    parser.add_argument("--start", type=local_day, help="first local energy day, inclusive")
    parser.add_argument("--end", type=local_day, help="last local energy day, inclusive")
    args = parser.parse_args(argv)
    if args.only == "routes":
        if args.start is not None or args.end is not None:
            parser.error("--start/--end are only for energy")
    elif args.start is None or args.end is None or args.start > args.end:
        parser.error("energy requires --start and --end in chronological order")
    mask = None
    if args.only != "energy":
        try:
            mask = configured_mask_m()
            if mask <= 0:
                raise ValueError
        except ValueError:
            parser.error("PERSONAL_HEALTH_HUB_TRACK_MASK_M must be positive and at most 50000")

    db_path = args.db.expanduser().resolve()
    if not db_path.is_file():
        parser.error("--db must be an existing initialized hub SQLite file")
    required = {"schema_migrations", "activities", "activity_streams"} | REQUIRED_V4_TABLES
    result = {}
    try:
        # Never create, migrate, or change settings persisted in the supplied DB.
        with closing(sqlite3.connect(db_path.as_uri() + "?mode=rw", uri=True, timeout=30)) as connection:
            connection.execute("PRAGMA foreign_keys=ON")
            tables = {r[0] for r in connection.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            if (not required <= tables
                    or connection.execute("SELECT MAX(version) FROM schema_migrations").fetchone()[0]
                    != max(SUPPORTED_SCHEMA_VERSIONS)):
                parser.error("--db must use the current initialized hub schema")
            # Each layer commits independently. Take the writer lock before input
            # reads to keep a consistent snapshot; routes manages its own lock.
            if args.start is not None and args.end is not None:
                with connection:
                    connection.execute("BEGIN IMMEDIATE")
                    result["energy"] = recompute_energy(connection, args.start, args.end)
            if args.only != "energy":
                result["routes"] = {"route_count": rebuild_routes(connection, mask_m=mask)["route_count"]}
    except (OSError, sqlite3.Error, ValueError) as error:
        parser.exit(1, f"derived rebuild failed: {type(error).__name__}\n")
    print(json.dumps(result, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

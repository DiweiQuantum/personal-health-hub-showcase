"""Read-only L2 endpoints over derived_session_features / derived_daily_health / derived_period_summary."""
from __future__ import annotations

from .scores import read_score_rows

import json
import logging
import math
import time
from datetime import date, datetime, timedelta, timezone
import sqlite3
from typing import Any

from fastapi import FastAPI, HTTPException, Query

from .features import DAILY_ALGORITHM, PERIOD_ALGORITHM, SESSION_ALGORITHM
from .glucose import _touches, gaps, glucose_agp, glucose_patterns, glucose_readings, readings, sensor_start_windows
from .power import ftp_estimates
from .l2 import choose_axis, load_grids

L2_ALGORITHMS = {
    SESSION_ALGORITHM: {
        "description": "Per-session features from 1-s resampled streams: Edwards HR zones and TRIMP, normalized power, mean-maximal power (5 s, 1, 5, 20 min), efficiency factor, aerobic decoupling, IF/TSS when an FTP is on record.",
        "evidence_level": "peer_reviewed_method",
        "references": ["Edwards S (1993) The Heart Rate Monitor Book", "Allen H, Coggan A, Training and Racing with a Power Meter",
                       "Friel J, The Cyclist's Training Bible (efficiency factor, decoupling)"],
        "caveats": ["zones are % of HRmax estimated from your own data", "gaps over 10 s break the series (moving time)",
                    "NP needs >= 20 min of power; decoupling needs >= 60 min after a 10-min warm-up",
                    "IF/TSS stay empty until an FTP is set (setting ftp_w)"],
    },
    DAILY_ALGORITHM: {
        "description": "One row per local day from HealthKit raw samples only (Apple Watch / iPhone first; intervals.icu is a workout reference and is not used here). Sleep timing, WASO, efficiency, sleeping heart rate and the Sleep Regularity Index are computed by the hub from raw sleep stages and heart-rate samples; vendor sleep scores are not imported. Glucose distribution per day from CGM readings.",
        "evidence_level": "consensus_definition",
        "references": ["Battelino T et al. (2019) Diabetes Care 42:1593-1603 (time in range)",
                       "Bergenstal RM et al. (2018) Diabetes Care 41:2275-2280 (GMI)",
                       "Phillips AJK et al. (2017) Sci Rep 7:3216 (Sleep Regularity Index)",
                       "Ohayon M et al. (2017) Sleep Health 3:6-19 (sleep efficiency, WASO)"],
        "caveats": ["sources are never averaged together",
                    "days without HealthKit data have no health values (older intervals.icu values are not used)",
                    "sleep efficiency only when the source records in-bed or awake samples; SRI only with 7 consecutive recorded nights",
                    "VO2max only from Apple's own estimate", "values outside plausibility ranges are dropped and listed",
                    "one source per field and day: Apple Watch / iPhone first, then other apps",
                    "steps/energy use the single source with the largest daily total (no cross-device summing)",
                    "sleep prefers a source with stage data (watch) over estimate-only apps such as AutoSleep",
                    "Garmin Connect resting HR is excluded (written on workout days, not a resting value)",
                    "sleep is counted to the wake-up day (18:00-18:00 window)",
                    "glucose ranges describe distribution only; they are not a diagnosis",
                    "days within 24 h of a CGM sensor start (first reading or after a >= 3 h gap) carry glucose_flags; readings then tend to be less accurate"],
    },
    PERIOD_ALGORITHM: {
        "description": "ISO weeks (Monday start) and calendar months: volume and load, Foster monotony and strain (complete weeks), health means, pooled glucose metrics, best power.",
        "evidence_level": "peer_reviewed_method",
        "references": ["Foster C (1998) Med Sci Sports Exerc 30:1164-1168", "Battelino T et al. (2019) Diabetes Care 42:1593-1603"],
        "caveats": ["the current period is partial (complete = false)",
                    "GMI only with >= 14 days of glucose data and >= 70 % coverage"],
    },
}


LOG = logging.getLogger("phh.analytics")


def latest_run_row(connection, job: str):
    """Newest derived_runs row for a job. Transient sqlite errors are retried and logged (message only)."""
    for attempt in range(3):
        try:
            return connection.execute("SELECT computed_at, params_json, summary_json FROM derived_runs WHERE job=?"
                                      " ORDER BY id DESC LIMIT 1", (job,)).fetchone()
        except sqlite3.OperationalError as exc:
            LOG.warning("derived_runs read failed (job=%s, attempt %d): %s", job, attempt + 1, exc)
            time.sleep(0.05 * (attempt + 1))
    return None


def _run(connection: sqlite3.Connection) -> dict[str, Any]:
    row = latest_run_row(connection, "l2")
    if not row:
        raise HTTPException(status_code=503, detail="analytics_not_computed")
    return {"computed_at": row[0], "params": json.loads(row[1]), "summary": json.loads(row[2])}


def _rows(connection: sqlite3.Connection, sql: str, args: tuple) -> list[dict[str, Any]]:
    cursor = connection.execute(sql, args)
    names = [d[0] for d in cursor.description]
    out = []
    for row in cursor.fetchall():
        item = {}
        for name, value in zip(names, row):
            if name.endswith("_json"):
                item[name[:-5]] = json.loads(value) if value else None
            elif isinstance(value, float):
                item[name] = round(value, 3)
            else:
                item[name] = value
        for drop in ("algorithm_version", "params_hash", "computed_at", "input_fingerprint"):
            item.pop(drop, None)
        out.append(item)
    return out


def session_streams(connection: sqlite3.Connection, activity_id: int, points: int) -> dict[str, Any]:
    """Heart rate / power / speed of one session, averaged into <= `points` equal time buckets.

    Uses the same stream (and the same cleaning: implausible samples dropped, gaps <= 10 s bridged)
    that L2 used for the session features. Times are seconds from the first sample; no clock time,
    GPS, device or activity name is returned. Buckets without data are null (pauses).
    """
    row = connection.execute("SELECT stream_activity_id FROM derived_session_features WHERE activity_id=?",
                             (activity_id,)).fetchone()
    if row is None:
        raise HTTPException(status_code=404, detail="session_not_found")
    out: dict[str, Any] = {"activity_id": activity_id, "step_s": None, "t": [], "hr": [], "power": [], "speed_kmh": [],
                           "glucose": [], "glucose_summary": None}
    if row[0] is None:
        return {**out, "reason": "no_streams"}
    meta = [(sid, name, basis, size) for sid, name, basis, size in connection.execute(
        "SELECT id, stream_name, time_basis, length(values_json) FROM activity_streams WHERE activity_id=?", (row[0],))]
    axis = choose_axis(meta)
    if axis is None:
        return {**out, "reason": "no_streams"}
    try:
        grids = load_grids(connection, axis[1])
    except (ValueError, TypeError, KeyError, json.JSONDecodeError):
        return {**out, "reason": "stream_parse_error"}
    seconds = set().union(*(g.keys() for g in grids.values())) if grids else set()
    if not seconds:
        return {**out, "reason": "no_samples"}
    t0, t1 = min(seconds), max(seconds)
    step = max(1, math.ceil((t1 - t0 + 1) / points))
    n = (t1 - t0) // step + 1
    out.update(step_s=step, t=[i * step for i in range(n)], moving_s=len(seconds))
    for role, key, scale, digits in (("hr", "hr", 1.0, 0), ("power", "power", 1.0, 0), ("speed", "speed_kmh", 3.6, 1)):
        grid = grids.get(role)
        if not grid:
            out[key] = []
            continue
        sums, counts = [0.0] * n, [0] * n
        for sec, value in grid.items():
            b = (sec - t0) // step
            sums[b] += value
            counts[b] += 1
        out[key] = [round(sums[i] / counts[i] * scale, digits) if counts[i] else None for i in range(n)]
    out.update(session_glucose(connection, t0, t1, step, n))
    return out


def session_glucose(connection: sqlite3.Connection, t0: int, t1: int, step: int, n: int) -> dict[str, Any]:
    """CGM readings on the session's time axis, plus before/after numbers (same windows as glucose_patterns).

    `glucose` has one slot per stream bucket (mean of readings in it, else null). `glucose_summary` is
    None when there is no reading during the session. Descriptive only, not a diagnosis.
    """
    since = datetime.fromtimestamp(t0, timezone.utc) - timedelta(days=2)       # look-back for sensor starts
    data = readings(connection, since, datetime.fromtimestamp(t1, timezone.utc) + timedelta(hours=2))
    during = [(t, v) for t, v, _ in data if t0 <= t <= t1]
    if not during:
        return {"glucose": [], "glucose_summary": None}
    sums, counts = [0.0] * n, [0] * n
    for t, v in during:
        b = min(int(t - t0) // step, n - 1)
        sums[b] += v
        counts[b] += 1
    pre = [v for t, v, _ in data if t0 - 1800 <= t < t0]
    post = [(t, v) for t, v, _ in data if t1 < t <= t1 + 7200]
    low = min(during, key=lambda p: p[1])
    post_low = min(post, key=lambda p: p[1]) if post else None
    windows = sensor_start_windows(data)
    holes = [{"from_s": int(g["from"] - t0), "to_s": int(g["to"] - t0), "minutes": g["minutes"], "kind": g["kind"]}
             for g in gaps([t for t, _, _ in data], t0, t1)]
    return {"glucose_gaps": holes,
            "glucose": [round(sums[i] / counts[i]) if counts[i] else None for i in range(n)],
            "glucose_summary": {
                "source": data[0][2], "n_during": len(during),
                "pre_30min_mean": round(sum(pre) / len(pre)) if pre else None,
                "start": round(during[0][1]), "end": round(during[-1][1]),
                "min_during": round(low[1]), "min_during_at_s": int(low[0] - t0),
                "post_2h_min": round(post_low[1]) if post_low else None,
                "post_2h_min_after_s": int(post_low[0] - t1) if post_low else None,
                "post_2h_n": len(post), "sensor_start": _touches(windows, t0, t1 + 1)}}


def register_l2_routes(app: FastAPI, connection: sqlite3.Connection, read_auth: list) -> None:
    @app.get("/api/analytics/daily", dependencies=read_auth)
    def daily(days: int = Query(30, ge=1, le=3660)) -> dict[str, Any]:
        run = _run(connection)
        items = _rows(connection, "SELECT * FROM derived_daily_health ORDER BY date_local DESC LIMIT ?", (days,))
        return {"algorithm": DAILY_ALGORITHM, **L2_ALGORITHMS[DAILY_ALGORITHM], "computed_at": run["computed_at"],
                "items": list(reversed(items))}

    @app.get("/api/analytics/sessions", dependencies=read_auth)
    def sessions(days: int = Query(30, ge=1, le=3660), sport: str | None = Query(None, max_length=32),
                 limit: int = Query(200, ge=1, le=2000)) -> dict[str, Any]:
        run = _run(connection)
        last = connection.execute("SELECT max(date_local) FROM derived_session_features").fetchone()[0]
        if last is None:
            return {"algorithm": SESSION_ALGORITHM, **L2_ALGORITHMS[SESSION_ALGORITHM], "computed_at": run["computed_at"], "items": []}
        sql = "SELECT * FROM derived_session_features WHERE date_local > date('now', ?)"
        args: list[Any] = [f"-{days} days"]
        if sport:
            sql += " AND sport = ?"
            args.append(sport)
        items = _rows(connection, sql + " ORDER BY date_local DESC, start_time_utc DESC LIMIT ?", (*args, limit))
        return {"algorithm": SESSION_ALGORITHM, **L2_ALGORITHMS[SESSION_ALGORITHM], "computed_at": run["computed_at"],
                "params": run["params"]["session"], "through": last, "items": list(reversed(items))}

    @app.get("/api/analytics/sessions/{activity_id}/streams", dependencies=read_auth)
    def streams(activity_id: int, points: int = Query(600, ge=50, le=3000)) -> dict[str, Any]:
        return session_streams(connection, activity_id, points)

    @app.get("/api/analytics/periods", dependencies=read_auth)
    def periods(period: str = Query("week", pattern="^(week|month)$"), limit: int = Query(12, ge=1, le=520)) -> dict[str, Any]:
        run = _run(connection)
        items = _rows(connection, "SELECT * FROM derived_period_summary WHERE period_type=? ORDER BY period_start DESC LIMIT ?",
                      (period, limit))
        for item in items:
            item["complete"] = bool(item["complete"])
        return {"algorithm": PERIOD_ALGORITHM, **L2_ALGORITHMS[PERIOD_ALGORITHM], "computed_at": run["computed_at"],
                "period": period, "items": list(reversed(items))}

    @app.get("/api/analytics/scores", dependencies=read_auth)
    def scores(days: int = Query(14, ge=1, le=400)) -> dict[str, Any]:
        """Custom, unvalidated recovery / sleep / load scores and components, newest last."""
        since = (date.today() - timedelta(days=days - 1)).isoformat()
        items: dict[str, dict[str, Any]] = {}
        rows = read_score_rows(connection, since)
        for d, name, value, cov, comps, missing, reason, ver, ev in rows:
            day = items.setdefault(d, {"date_local": d})
            day[name] = {"value": value, "coverage": cov, "components": json.loads(comps), "missing": json.loads(missing),
                         "reason": reason, "algorithm_version": ver, "evidence_level": ev}
        return {"items": list(items.values())}

    @app.get("/api/analytics/ftp-estimate", dependencies=read_auth)
    def ftp_estimate() -> dict[str, Any]:
        from datetime import datetime
        return ftp_estimates(connection, datetime.now().astimezone().date())

    @app.get("/api/analytics/glucose", dependencies=read_auth)
    def glucose(days: int = Query(14, ge=7, le=90)) -> dict[str, Any]:
        from datetime import datetime
        return glucose_patterns(connection, datetime.now().astimezone().date(), days)

    @app.get("/api/analytics/glucose/readings", dependencies=read_auth)
    def glucose_readings_endpoint(hours: int = Query(24, ge=1, le=72)) -> dict[str, Any]:
        return glucose_readings(connection, hours)

    @app.get("/api/analytics/glucose/agp", dependencies=read_auth)
    def glucose_agp_endpoint(days: int = Query(14, ge=7, le=90)) -> dict[str, Any]:
        from datetime import datetime
        return glucose_agp(connection, datetime.now().astimezone().date(), days)

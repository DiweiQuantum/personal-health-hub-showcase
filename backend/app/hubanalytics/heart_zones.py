"""Source-backed, unvalidated personal heart-zone and running-pace candidates."""
from __future__ import annotations

import hashlib
import json
import math
import sqlite3
from bisect import bisect_right
from collections import defaultdict
from contextlib import contextmanager
from datetime import date, datetime, timedelta
from statistics import median
from typing import Any, Mapping

from ..checkin import today_hkt
from ..reconcile import SOURCE_PRIORITY, canonical_activities

ALGORITHM = "personal-heart-zones-v1"
RUNNING_ALGORITHM = "running-threshold-pace-v1"
SPORTS = {"cycling": ("bike", "biking", "virtual_ride"), "running": ("trail_run",)}
HR = ("heart_rate", "heartrate", "hr", "heart_rate_bpm")
SPEED = ("enhanced_speed", "speed", "velocity_smooth")
DISTANCE = ("distance", "distance_m")


def _sport(value: str) -> str:
    from .l2 import sport_of

    key = value.strip().lower().replace("-", "_")
    standard = sport_of(key)
    if standard in ("ride", "run"):
        return {"ride": "cycling", "run": "running"}[standard]
    return next((sport for sport, aliases in SPORTS.items() if key in aliases), "")


def _number(value: Any) -> float | None:
    if isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value):
        return float(value)
    return None


def _activities(connection: sqlite3.Connection, sport: str, day: date):
    """Canonical sport/date, with stream fallbacks within a group (not across activities)."""
    since = day - timedelta(days=729)
    original_factory = connection.row_factory
    try:
        canonical = canonical_activities(connection)
    finally:
        connection.row_factory = original_factory
    members = defaultdict(list)
    for group, aid, source in connection.execute(
        "SELECT m.group_id, a.id, a.source_system FROM canonical_activity_members m JOIN activities a ON a.id=m.activity_id"
    ):
        members[group].append((SOURCE_PRIORITY.get(source, 9), aid))
    for session in canonical:
        local = session["date_local"]
        if local and since.isoformat() <= local <= day.isoformat() and _sport(session["activity_type"] or "") == sport:
            yield local, [aid for _, aid in sorted(members[session["group_id"]])]
    # Imports can be inspected before reconciliation, but never re-add grouped members.
    for aid, kind, local in connection.execute(
        "SELECT a.id, a.activity_type, substr(COALESCE(a.start_time_local, a.start_time_utc),1,10) "
        "FROM activities a LEFT JOIN canonical_activity_members m ON a.id=m.activity_id "
        "WHERE m.activity_id IS NULL AND substr(COALESCE(a.start_time_local,a.start_time_utc),1,10) BETWEEN ? AND ?",
        (since.isoformat(), day.isoformat()),
    ):
        if _sport(kind) == sport:
            yield local, [aid]


def _series(connection: sqlite3.Connection, aid: int, names: tuple[str, ...]):
    """Return real timestamps (or explicit fixed cadence) and preserve missing slots."""
    from .l2 import TIME_AXES, _epoch

    marks = ",".join("?" for _ in (*names, "timestamp", "time"))
    rows = defaultdict(list)
    for name, unit, basis, blob in connection.execute(
        f"SELECT lower(stream_name),lower(trim(unit)),time_basis,values_json FROM activity_streams "
        f"WHERE activity_id=? AND lower(stream_name) IN ({marks}) ORDER BY id DESC", (aid, *names, "timestamp", "time"),
    ):
        try:
            values = json.loads(blob)
        except (TypeError, ValueError):
            continue
        if isinstance(values, list) and values:
            rows[name].append((unit, basis, values))
    factors = ({"bpm": 1, "count/min": 1, "provider": 1} if names == HR else
               {"m/s": 1, "km/h": 1/3.6, "mph": .44704, "provider": 1} if names == SPEED else
               {"m": 1, "km": 1000, "provider": 1})
    for name in names:
        for unit, basis, raw in rows.get(name, []):
            if unit not in factors:
                continue
            axis = next((values for axis_name, axis_basis, companion in TIME_AXES if companion == basis
                         for _, candidate_basis, values in rows.get(axis_name, [])
                         if axis_basis == candidate_basis and len(values) == len(raw)), None)
            interval = 1.0
            if axis is not None:
                times = [_epoch(t) for t in axis]
            else:
                try:
                    if basis.endswith("hz"):
                        interval = 1 / float(basis[:-2])
                    elif basis.endswith("s"):
                        interval = float(basis[:-1])
                    else:
                        continue
                except (ValueError, ZeroDivisionError):
                    continue
                if not 0.05 <= interval <= 10:
                    continue
                times = [i * interval for i in range(len(raw))]
            keys = ("value", "hr", "heart_rate", "bpm", "speed", "velocity", "distance")
            values = [next((_number(v[k]) for k in keys if k in v), None) if isinstance(v, dict) else _number(v)
                      for v in raw]
            yield [(t if _number(t) is not None else None, v * factors[unit] if v is not None else None)
                   for t, v in zip(times, values)], interval


def _runs(samples, interval: float, low: float, high: float, *, hr: bool = False, ends=None):
    """Yield intervals of observed signal; gaps, dropouts and spikes do not join runs."""
    clean = [(t, v if v is not None and low <= v <= high else None) for t, v in samples]
    run = []
    def observed_end(t):
        return ends[t] if ends is not None else t + interval

    for i, (t, v) in enumerate(clean):
        if hr and v is not None and 0 < i < len(clean) - 1 and t is not None:
            a_t, a = clean[i-1]; b_t, b = clean[i+1]
            if a is not None and b is not None and a_t is not None and b_t is not None and (
                0 < t-a_t <= 10 and 0 < b_t-t <= 10 and abs(a-b) <= 15 and abs(v-a) > 15 and abs(v-b) > 15
            ):
                v = None
        if run and (t is None or v is None or not 0 < t-run[-1][0] <= 10 or (hr and abs(v-run[-1][1]) > 15)):
            yield run, observed_end(run[-1][0])
            run = []
        if t is not None and v is not None:
            run.append((t, v))
    if run:
        yield run, observed_end(run[-1][0])


def _rolling_best(run, stop: float, seconds: int) -> float | None:
    start = run[0][0]
    if stop - start < seconds:
        return None
    times, values = map(list, zip(*run))
    times.append(stop)
    prefix = [0.0]
    for i, value in enumerate(values):
        prefix.append(prefix[-1] + value * (times[i + 1] - times[i]))

    def integral(t):
        i = bisect_right(times, t) - 1
        return prefix[i] + values[i] * (t-times[i]) if i < len(values) else prefix[i]

    # A piecewise-linear integral can attain its max when either edge meets a sample.
    return max((integral(end) - integral(end - seconds)) / seconds
               for end in (*times, *(t + seconds for t in times)) if start + seconds <= end <= stop)


def healthkit_quantity_rows(connection: sqlite3.Connection, kind: str, *, default_tz: str = "Asia/Singapore"):
    """Current raw quantities plus non-superseded legacy HealthKit samples, on local dates."""
    from .l2 import _Zones, _epoch, healthkit_current_bodies

    zones = _Zones(default_tz)
    typ = f"HKQuantityTypeIdentifier{kind}"
    have_raw = connection.execute("SELECT 1 FROM sqlite_master WHERE name='healthkit_raw_tombstones'").fetchone()
    for _, body in healthkit_current_bodies(connection, [typ]):
        start = _number(body.get("start"))
        if start is None:
            continue
        tz = body.get("timezone") or (body.get("metadata") or {}).get("HKTimeZone")
        source = body.get("source") or {}
        unit = body.get("unit") or {"RestingHeartRate":"count/min", "BodyMass":"kg"}.get(kind)
        yield zones.local(start, tz).date(), body.get("value"), unit, source.get("bundle") or source.get("name") or "HealthKit"
    if not connection.execute("SELECT 1 FROM sqlite_master WHERE name='healthkit_samples'").fetchone():
        return
    raw_filter = (" AND NOT EXISTS (SELECT 1 FROM healthkit_raw_tombstones t WHERE t.type=? AND t.uuid=lower(s.source_record_id))"
                  " AND NOT EXISTS (SELECT 1 FROM healthkit_raw_complete_snapshots r WHERE r.type=? AND r.uuid=lower(s.source_record_id))") if have_raw else ""
    for start, tz, value, unit, source in connection.execute(
        "SELECT s.start_time_utc,s.timezone,s.value,s.unit,COALESCE(s.source_bundle_id,s.source_name,'HealthKit') "
        "FROM healthkit_samples s WHERE s.metric_type IN (?,?) "
        "AND s.id=(SELECT max(n.id) FROM healthkit_samples n WHERE n.source_record_id=s.source_record_id) "
        "AND NOT EXISTS (SELECT 1 FROM healthkit_deletions d WHERE d.source_record_id=s.source_record_id)" + raw_filter,
        (typ, kind, typ, typ) if have_raw else (typ, kind),
    ):
        epoch = _epoch(start)
        if epoch is not None:
            yield zones.local(epoch, tz).date(), value, unit, source


def _resting_hr(connection: sqlite3.Connection, day: date) -> tuple[float | None, int]:
    since = day - timedelta(days=27)
    daily = defaultdict(list)
    for local, value, unit, source in healthkit_quantity_rows(connection, "RestingHeartRate"):
        if since <= local <= day and source.lower().startswith("com.apple.health") and unit in ("bpm", "count/min"):
            if (v := _number(value)) is not None and 25 <= v <= 120:
                daily[local.isoformat()].append(v)
    fallback = defaultdict(list)
    for local, value, unit, source in connection.execute(
        "SELECT date_local,value,unit,source_system FROM wellness_daily WHERE date_local BETWEEN ? AND ? AND "
        "(lower(metric_name) IN ('restinghr','restingheartrate','resting_hr') OR lower(metric_name) LIKE '%resting%heart%')",
        (since.isoformat(), day.isoformat()),
    ):
        if local not in daily and "apple" in source.lower() and unit in ("bpm", "count/min"):
            if (v := _number(value)) is not None and 25 <= v <= 120:
                fallback[local].append(v)
    values = [median(values) for values in (daily | fallback).values()]
    return (median(values) if values else None, len(values))


def heart_zone_candidate(connection: sqlite3.Connection, day: date, sport: str) -> dict[str, Any]:
    sport = _sport(sport)
    if sport not in SPORTS:
        raise ValueError("sport_must_be_cycling_or_running")
    maxes = []; lthrs = []
    for local, members in _activities(connection, sport, day):
        for aid in members:
            evidence = False
            for samples, interval in _series(connection, aid, HR):
                for run, stop in _runs(samples, interval, 31, 240, hr=True):
                    if len(run) < 2 or stop - run[0][0] < 5:
                        continue
                    evidence = True
                    five_second = _rolling_best(run, stop, 5)
                    if five_second is not None:
                        maxes.append((five_second, local))
                    for mins in (20, 30, 40, 60):
                        best = _rolling_best(run, stop, mins * 60)
                        if best is not None and best >= 100:
                            lthrs.append((best * (1 if mins == 30 else .95), local, f"{mins}min"))
                if evidence:
                    break
            if evidence:
                break
    # A high quantile of supported session peaks, not an isolated maximum sample.
    maxes.sort()
    hr_max, max_day = maxes[min(len(maxes)-1, int(.995*len(maxes)))] if maxes else (None, None)
    lthr, lthr_day, method = max(lthrs, default=(None, None, None))
    fractions = (.81, .90, .94, 1.00) if sport == "cycling" else (.85, .90, .95, 1.00)
    cuts = [None, *(round(lthr*f) for f in fractions), None] if lthr is not None else []
    zones = [{"zone":i+1,"min_bpm":low,"max_bpm_exclusive":high} for i,(low,high) in enumerate(zip(cuts,cuts[1:]))]
    hr_rest, rest_n = _resting_hr(connection, day)
    payload = {"algorithm": ALGORITHM, "sport": sport, "as_of": day.isoformat(), "window_start": (day - timedelta(days=729)).isoformat(),
               "hr_max": round(hr_max) if hr_max is not None else None, "hr_max_date": max_day,
               "lthr": round(lthr) if lthr is not None else None, "lthr_date": lthr_day, "lthr_method": method,
               "hr_rest": round(hr_rest, 1) if hr_rest is not None else None, "resting_hr_samples": rest_n, "supported_hr_runs":len(maxes), "lthr_windows":len(lthrs), "zones":zones,
               "status":"candidate" if None not in (hr_max, lthr, hr_rest) else "insufficient_data",
               "evidence_level": "custom_unvalidated"}
    payload["candidate_token"] = hashlib.sha256(json.dumps(payload, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
    return payload


@contextmanager
def _confirmation_snapshot(connection):
    """Keep revalidation and persistence in the same SQLite snapshot."""
    connection.execute("SAVEPOINT confirm_zone_candidate")
    try:
        yield
    except BaseException:
        connection.execute("ROLLBACK TO confirm_zone_candidate")
        raise
    finally:
        connection.execute("RELEASE confirm_zone_candidate")


def confirm_zone_candidate(connection: sqlite3.Connection, candidate: dict[str, Any], candidate_token: str, *, authenticated: bool = False, confirmed_by: str = "user") -> dict[str, Any]:
    if authenticated is not True:
        raise PermissionError("authenticated_confirmation_required")
    if not isinstance(candidate, Mapping) or not candidate_token or candidate.get("candidate_token") != candidate_token:
        raise ValueError("stale_candidate_token")
    try:
        day = date.fromisoformat(candidate["as_of"])
    except (KeyError, TypeError, ValueError):
        raise ValueError("invalid_candidate_dates") from None
    sport = candidate.get("sport")
    if not isinstance(sport, str) or sport not in SPORTS or not date(1902, 1, 1) <= day <= today_hkt():
        raise ValueError("invalid_candidate_range")
    with _confirmation_snapshot(connection):
        current = heart_zone_candidate(connection, day, sport)
        if current["candidate_token"] != candidate_token or any(candidate.get(k) != v for k, v in current.items()):
            raise ValueError("stale_candidate_token")
        for key, low, high in (("hr_max", 80, 240), ("hr_rest", 25, 120), ("lthr", 70, 230)):
            if (v := _number(current[key])) is None or not low <= v <= high:
                raise ValueError("invalid_candidate_range")
        if not current["hr_rest"] < current["lthr"] <= current["hr_max"]:
            raise ValueError("invalid_candidate_range")
        value = {k: current[k] for k in ("sport", "hr_max", "hr_rest", "lthr", "algorithm")}
        value["confirmed_by"] = confirmed_by
        connection.execute(
            "INSERT INTO athlete_settings_history(setting_name,value_json,unit,effective_from,effective_to,source_system,source_record_id) "
            "VALUES (?,?,?,?,?,?,?) ON CONFLICT(setting_name,effective_from,source_system) DO UPDATE SET "
            "value_json=excluded.value_json,source_record_id=excluded.source_record_id,effective_to=NULL "
            "WHERE source_record_id IS NOT excluded.source_record_id",
            (f"heart_zones_{sport}", json.dumps(value, sort_keys=True), "bpm", day.isoformat(), None, "phh_user", candidate_token),
        )
    return value


def confirmed_zone_parameters(connection: sqlite3.Connection, day: date, sport: str) -> dict[str, Any]:
    sport = _sport(sport)
    row = connection.execute(
        "SELECT value_json FROM athlete_settings_history WHERE setting_name=? AND source_system='phh_user' "
        "AND effective_from<=? AND (effective_to IS NULL OR effective_to>?) ORDER BY effective_from DESC,id DESC LIMIT 1",
        (f"heart_zones_{sport}", day.isoformat(), day.isoformat()),
    ).fetchone()
    try:
        value = json.loads(row[0]) if row else {}
    except (TypeError, ValueError):
        value = {}
    value = value if isinstance(value, dict) else {}
    return {k: _number(value.get(k)) for k in ("hr_max", "hr_rest", "lthr")}


def _distance_speed(samples):
    """Distance is cumulative; only differences between adjacent observed points give speed."""
    for (a, x), (b, y) in zip(samples, samples[1:]):
        yield a, b, (y-x)/(b-a) if None not in (a, x, b, y) and 0 < b-a <= 10 and y >= x >= 0 else None


def running_threshold(connection: sqlite3.Connection, today: date) -> dict[str, Any]:
    best = None
    for local, members in _activities(connection, "running", today):
        for aid in members:
            effort = None
            for names in (SPEED, DISTANCE):
                for samples, interval in _series(connection, aid, names):
                    ends = None
                    if names == DISTANCE:
                        timed = list(_distance_speed(samples))
                        ends = {a: b for a, b, v in timed if v is not None}
                        samples = [(a, v) for a, _, v in timed]
                    for run, stop in _runs(samples, interval, 0, 12, ends=ends):
                        avg = _rolling_best(run, stop, 1800)
                        if avg is not None and avg > 0:
                            effort = max(effort or 0, avg)
                    if effort is not None:
                        break
                if effort is not None:
                    break
            if effort is not None:
                best = max(best or (0, ""), (effort, local))
                break
    result = {"algorithm": RUNNING_ALGORITHM, "as_of": today.isoformat(), "threshold_pace_s_per_km": None,
              "speed_m_s": None, "pace_zones": {}, "status":"insufficient_data", "evidence_level": "custom_unvalidated"}
    if best is None:
        return result
    speed, local = best
    limits = [0, *(round(speed * p, 3) for p in (.75, .85, .95, 1.05)), None]
    zones = {f"z{i+1}": {"min_speed_m_s": lower, "max_speed_m_s": upper}
             for i, (lower, upper) in enumerate(zip(limits, limits[1:]))}
    return {**result, "status":"candidate", "threshold_pace_s_per_km": round(1000/speed, 1), "speed_m_s": round(speed, 3), "pace_zones": zones, "date": local}


zone_candidate = heart_zone_candidate
confirm_heart_zone_candidate = confirm_zone_candidate


def register_heart_zone_routes(app: Any, connection: sqlite3.Connection, read_auth: list, *, write_auth: list) -> None:
    """Standalone registrar; the parent supplies authenticated read/write dependencies."""
    from fastapi import Body, HTTPException, Query

    if not read_auth or not write_auth:
        raise ValueError("heart_zone_authentication_required")

    def parse_day(day: str | None) -> date:
        requested = date.fromisoformat(day) if day is not None else today_hkt()
        if not date(1902, 1, 1) <= requested <= today_hkt():
            raise ValueError("invalid_day")
        return requested

    @app.get("/api/analytics/heart-zones/candidate", dependencies=read_auth)
    def get_candidate(day: str | None = Query(None), sport: str = Query("cycling")) -> dict[str, Any]:
        try:
            return heart_zone_candidate(connection, parse_day(day), sport)
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from None

    @app.post("/api/analytics/heart-zones/confirm", dependencies=[*read_auth, *write_auth])
    def confirm_candidate(body: dict[str, Any] = Body(...)) -> dict[str, Any]:
        try:
            return confirm_zone_candidate(connection, body.get("candidate", body), str(body.get("candidate_token", "")), authenticated=True)
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from None
        except sqlite3.OperationalError as exc:
            if getattr(exc, "sqlite_errorcode", 0) & 0xff in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED):
                raise HTTPException(409, "candidate_confirmation_conflict") from None
            raise

    @app.get("/api/analytics/running-threshold", dependencies=read_auth)
    def get_running_threshold(day: str | None = Query(None)) -> dict[str, Any]:
        try:
            return running_threshold(connection, parse_day(day))
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from None

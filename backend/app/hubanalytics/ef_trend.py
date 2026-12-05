"""Read-only, context-specific rolling cycling efficiency estimates.

The selection filters approximate steadiness; they do not establish fixed-HR exercise.
"""
from __future__ import annotations

import json
import math
import sqlite3
import statistics
from collections import defaultdict
from datetime import date, timedelta


def _number(value):
    try:
        value = float(value)
        return value if math.isfinite(value) else None
    except (TypeError, ValueError, OverflowError):
        return None


def _eligible(row, hr_max):
    _, _, _, duration, hr_s, hr, power_s, power, np, ef, basis, decoupling = row
    duration, hr_s, hr, power_s, power, np, ef = map(
        _number, (duration, hr_s, hr, power_s, power, np, ef))
    if any(v is None for v in (duration, hr_s, hr, power_s, power, np, ef)):
        return False
    if duration < 1200 or min(power, np, ef) <= 0 or basis != "np_per_hr":
        return False
    if not (0.6 * hr_max <= hr <= 0.85 * hr_max
            and 0.8 <= hr_s / duration <= 1.1
            and 0.8 <= power_s / duration <= 1.1
            and 0.95 <= np / power <= 1.05):
        return False
    if decoupling is None:
        return duration < 4200
    decoupling = _number(decoupling)
    return decoupling is not None and abs(decoupling) <= 5


def build_ef_trend(connection: sqlite3.Connection, dates: list[str]) -> dict:
    result = {"algorithm": "ef-trend-v1", "evidence_level": "custom_unvalidated",
              "window_days": 28, "status": "l2_unavailable", "hr_max_bpm": None,
              "hr_max_basis": None, "run_skip_reason": "no_grade_adjustment", "series": []}
    tables = {r[0] for r in connection.execute(
        "SELECT name FROM sqlite_master WHERE type='table' AND name IN ('derived_runs', 'derived_session_features')")}
    if len(tables) != 2:
        return result
    run = connection.execute("SELECT params_json FROM derived_runs WHERE job=? ORDER BY id DESC LIMIT 1", ("l2",)).fetchone()
    if not run:
        return result
    try:
        params = json.loads(run[0])
        hr_max = _number(params.get("session", {}).get("hr_max"))
    except (TypeError, ValueError, AttributeError):
        hr_max = None
    if hr_max is None or hr_max <= 0:
        result["status"] = "hr_max_missing"
        return result
    result.update(status="ok", hr_max_bpm=hr_max, hr_max_basis="l2.session.hr_max")
    if not dates:
        return result
    parsed = [date.fromisoformat(day) for day in dates]
    start = (min(parsed) - timedelta(days=27)).isoformat()
    end = max(parsed).isoformat()
    rows = connection.execute(
        "SELECT date_local, activity_type, stream_source, duration_s, hr_s, avg_hr_stream, "
        "power_s, avg_power_w, np_w, efficiency_factor, ef_basis, decoupling_pct "
        "FROM derived_session_features WHERE sport='ride' AND date_local BETWEEN ? AND ?", (start, end))
    contexts = defaultdict(list)
    for row in rows:
        day, activity_type, source = row[:3]
        if not isinstance(activity_type, str) or not activity_type.strip() or not isinstance(source, str) or not source.strip():
            continue
        key = (activity_type.strip().lower(), source.strip().lower())
        contexts[key].append((day, _number(row[9]) if _eligible(row, hr_max) else None))
    for (activity_type, source), sessions in sorted(contexts.items()):
        points = []
        for day, parsed_day in zip(dates, parsed):
            lower = (parsed_day - timedelta(days=27)).isoformat()
            window = [ef for session_day, ef in sessions if lower <= session_day <= day]
            accepted = [ef for ef in window if ef is not None]
            total, n = len(window), len(accepted)
            points.append({"date": day, "median_ef": statistics.median(accepted) if n else None,
                           "n": n, "total": total, "coverage": n / total if total else None})
        result["series"].append({"sport": "ride", "activity_type": activity_type, "stream_source": source,
                                 "basis": "np_per_hr", "unit": "W/bpm", "points": points})
    return result

"""Ride fueling x glucose (descriptive only; custom_unvalidated, not a diagnosis, not a prescription).

For each ride the CGM readings from 60 min before the start to 120 min after the end are put on the
ride's own time axis (minute 0 = start).

  pre_value      last reading in the 20 min before the start
  during_min     lowest reading between start and end, and its minute
  fall_rate      steepest fall between two in-ride readings (the pre value counts as minute <= 0)
                 that are 14-31 min apart, mg/dL per minute (positive = falling)
  onset_minute   first in-ride reading at least ONSET_DROP below the pre value
  low_minutes    in-ride time below 3.9 mmol/L; each reading stands for the time to the next one,
                 capped at the sensor's nominal interval
  rebound_peak   highest reading in the 120 min after the end

A ride is "covered" with at least 3 in-ride readings and one per 15 min on average. Rides touching the
first 24 h of a sensor are shown but left out of group patterns. Groups (duration x intensity) with fewer
than MIN_GROUP rides are listed only.

CARBOHYDRATE GUIDANCE IS NEVER DRIVEN BY GLUCOSE. In people without diabetes liver output keeps blood
glucose normal (or raised, at high intensity) until liver glycogen is nearly gone, muscle glycogen can be
empty at a normal reading, and CGM lags blood by about 5-15 min and is less accurate during exercise. So
fueling_guidance() takes duration and intensity only. Glucose is used for three descriptive things: lows
during / after the ride, rebound and evening variability, and second-half power fade while glucose stayed
normal. Recorded in-ride intake (meals.jsonl entries with carbs_g inside the ride) is compared with the
guidance; without a record the user is prompted to log it.
"""
from __future__ import annotations

import bisect
import json
import os
import sqlite3
import statistics
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from .features import nominal_interval_s
from .glucose import gaps, readings, sensor_start_windows
from .l2 import _epoch, choose_axis, load_grids

FUELING_ALGORITHM = "ride-fueling-v1"
EVIDENCE = "custom_unvalidated"
PRE_S = 3600
POST_S = 7200
PRE_VALUE_S = 1200
LOW_MG_DL = 3.9 * 18.016
ONSET_DROP = 20.0          # mg/dL (about 1.1 mmol/L) below the pre-ride value
MIN_RIDE_S = 1200
MIN_GROUP = 5
FASTED_HOURS = 8.0
FED_HOURS = 4.0
MEAL_LOOKBACK_HOURS = 16.0
# General sports-nutrition guidance (not personal): Thomas, Erdman & Burke 2016 (ACSM/AND/DC position
# statement, Med Sci Sports Exerc 48:543); Jeukendrup 2014, Sports Med 44:S25.
# (upper bound of ride minutes, (g/h low, g/h high), needs glucose + fructose)
CARB_GUIDE = ((75, (0, 0), False), (150, (30, 60), False), (float("inf"), (60, 90), True))
CARB_HIGH_IF = 0.75        # at or above this intensity factor, lean to the upper half of the range
FADE_PCT = 10.0            # second-half mean power this far below the first half counts as a fade
EVENING_HOURS = (18, 24)   # local hours of the ride day used for evening variability
FIXED_NOTICE = "血糖正常不代表糖原充足，补给按时长和强度来，不要等血糖掉。"
LOG_PROMPT = "暂无补给记录"
NOTE = ("Descriptive patterns from your own CGM, not a diagnosis. CGM lags blood glucose and is less reliable "
        "during exercise and in the first 24 h of a sensor.")


def default_meals_path() -> Path | None:
    value = os.environ.get("PERSONAL_HEALTH_HUB_MEALS")
    return Path(value).expanduser() if value else None


def fueling_guidance(minutes: float, intensity_factor: float | None = None) -> dict[str, Any]:
    """Carbohydrate per hour from duration and intensity ONLY. Deliberately has no glucose input."""
    _, (lo, hi), mixed = next(row for row in CARB_GUIDE if minutes < row[0] or row[0] == float("inf"))
    lean = "upper_half" if hi and intensity_factor and intensity_factor >= CARB_HIGH_IF else None
    return {"g_per_hour": [lo, hi], "lean": lean, "glucose_plus_fructose": mixed,
            "basis": "general_duration_intensity_guideline", "driven_by_glucose": False}


def load_intake(path: Path | None, tz: str = "Asia/Hong_Kong") -> list[tuple[float, float]]:
    """[(epoch, grams of carbohydrate)] from any meals.jsonl entry with a time and carbs_g
    (or carbs_g_lower / carbs_g_upper, taken at the midpoint)."""
    if path is None:
        return []
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except (OSError, UnicodeDecodeError):
        return []
    zone, out = ZoneInfo(tz), []
    for line in lines:
        try:
            meal = json.loads(line)
            grams = meal.get("carbs_g")
            if grams is None:
                grams = (meal["carbs_g_lower"] + meal["carbs_g_upper"]) / 2
            local = datetime.fromisoformat(f"{meal['date']}T{meal['time_local']}")
            if isinstance(grams, bool) or not 0 <= grams <= 1000:
                continue
        except (ValueError, TypeError, KeyError, AttributeError):
            continue
        out.append((local.replace(tzinfo=zone).timestamp(), float(grams)))
    return sorted(out)


def intake_comparison(start: float, end: float, intake: list[tuple[float, float]], guide: dict) -> dict[str, Any]:
    grams = [g for t, g in intake if start <= t <= end]
    if not grams:
        return {"recorded": False, "g_per_hour": None, "vs_guidance": None, "prompt": LOG_PROMPT}
    rate = sum(grams) / ((end - start) / 3600)
    lo, hi = guide["g_per_hour"]
    verdict = "below" if rate < lo else "above" if hi and rate > hi else "within"
    return {"recorded": True, "g_per_hour": round(rate), "vs_guidance": verdict if hi else "not_required",
            "prompt": None}


def fade(grid: dict[int, float], start: float, end: float) -> float | None:
    """Percent change of the second-half mean versus the first half; needs 10 min of data in each half."""
    middle = (start + end) / 2
    first = [v for s, v in grid.items() if start <= s < middle]
    second = [v for s, v in grid.items() if middle <= s <= end]
    if len(first) < 600 or len(second) < 600 or statistics.fmean(first) <= 0:
        return None
    return round(100 * (statistics.fmean(second) / statistics.fmean(first) - 1), 1)


def evening_glucose(data: list[tuple], times: list[float], start: float, tz: str) -> dict[str, Any] | None:
    local = datetime.fromtimestamp(start, ZoneInfo(tz))
    day = local.replace(hour=0, minute=0, second=0, microsecond=0)
    lo = max(day.timestamp() + EVENING_HOURS[0] * 3600, start)
    hi = day.timestamp() + EVENING_HOURS[1] * 3600
    values = [data[k][1] for k in range(bisect.bisect_left(times, lo), bisect.bisect_left(times, hi))]
    if len(values) < 6:
        return None
    mean = statistics.fmean(values)
    return {"n": len(values), "mean": round(mean, 1), "min": round(min(values), 1), "max": round(max(values), 1),
            "cv_pct": round(100 * statistics.pstdev(values) / mean, 1)}


def load_meals(path: Path | None, tz: str = "Asia/Hong_Kong") -> list[float]:
    """Epoch times of recorded meals/snacks (nutrition-journal meals.jsonl). Entries without a time are
    skipped; drinks and 'other' are skipped because they may carry no energy."""
    if path is None:
        return []
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except (OSError, UnicodeDecodeError):
        return []
    zone = ZoneInfo(tz)
    out = []
    for line in lines:
        try:
            meal = json.loads(line)
            if meal.get("meal_type") not in ("breakfast", "lunch", "snack", "dinner") or not meal.get("time_local"):
                continue
            local = datetime.fromisoformat(f"{meal['date']}T{meal['time_local']}")
        except (ValueError, TypeError, KeyError, AttributeError):
            continue
        out.append(local.replace(tzinfo=zone).timestamp())
    return sorted(out)


def fasting_state(start: float, meals: list[float]) -> dict[str, Any]:
    """'unknown' unless a meal is recorded in the MEAL_LOOKBACK_HOURS before the start. 'fasted' only
    means no meal is *recorded* in the last 8 h."""
    i = bisect.bisect_right(meals, start)
    hours = (start - meals[i - 1]) / 3600 if i else None
    if hours is None or hours > MEAL_LOOKBACK_HOURS:
        return {"state": "unknown", "hours_since_meal": None}
    state = "fed" if hours < FED_HOURS else "fasted" if hours >= FASTED_HOURS else "in_between"
    return {"state": state, "hours_since_meal": round(hours, 1)}


def ride_metrics(points: list[tuple[float, float]], duration_min: float, interval_min: float) -> dict[str, Any]:
    """points: [(minute from start, mg/dL)] sorted, covering -60 .. duration+120."""
    pre = [(m, v) for m, v in points if -PRE_VALUE_S / 60 <= m <= 0]
    during = [(m, v) for m, v in points if 0 < m <= duration_min]
    post = [(m, v) for m, v in points if duration_min < m <= duration_min + POST_S / 60]
    covered = len(during) >= max(3, duration_min / 15)
    out: dict[str, Any] = {"covered": covered, "readings_during": len(during),
                           "pre_value": round(pre[-1][1], 1) if pre else None,
                           "during_min": None, "during_min_minute": None, "fall_rate": None,
                           "onset_minute": None, "low_minutes": None, "post_low_minutes": None,
                           "rebound_peak": None, "rebound_peak_minute_after": None}
    if post:
        m, v = max(post, key=lambda p: p[1])
        out["rebound_peak"], out["rebound_peak_minute_after"] = round(v, 1), round(m - duration_min)
    if not covered:
        return out
    m_min, v_min = min(during, key=lambda p: p[1])
    out["during_min"], out["during_min_minute"] = round(v_min, 1), round(m_min)
    series = pre[-1:] + during
    rates = [(va - vb) / (mb - ma) for i, (ma, va) in enumerate(series) for mb, vb in series[i + 1:]
             if 14 <= mb - ma <= 31]
    if rates:
        out["fall_rate"] = round(max(0.0, max(rates)), 2)
    if pre:
        out["onset_minute"] = next((round(m) for m, v in during if v <= pre[-1][1] - ONSET_DROP), None)

    def low_time(start: float, end: float) -> float:
        total = 0.0
        for i, (m, v) in enumerate(points):
            following = points[i + 1][0] if i + 1 < len(points) else m + interval_min
            if v < LOW_MG_DL:
                total += max(0.0, min(end, m + min(interval_min, following - m)) - max(start, m))
        return round(total, 1)

    out["low_minutes"] = low_time(0, duration_min)
    out["post_low_minutes"] = low_time(duration_min, duration_min + POST_S / 60)
    return out


def duration_group(minutes: float) -> str:
    return "under_60" if minutes < 60 else "60_90" if minutes <= 90 else "over_90"


def intensity_group(intensity_factor: float | None, avg_hr: float | None, hr_max: float | None) -> tuple[str, str | None]:
    if intensity_factor:
        value, edges, basis = intensity_factor, (0.65, 0.80), "intensity_factor"
    elif avg_hr and hr_max:
        value, edges, basis = avg_hr / hr_max, (0.70, 0.80), "avg_hr_over_hr_max"
    else:
        return "unknown", None
    return ("easy" if value < edges[0] else "moderate" if value <= edges[1] else "hard"), basis


def _hr_max(connection: sqlite3.Connection) -> float | None:
    try:
        row = connection.execute("SELECT params_json FROM derived_runs WHERE job='hubanalytics' ORDER BY id DESC LIMIT 1").fetchone()
        return json.loads(row[0])["load"]["hr_max"] if row else None
    except (sqlite3.OperationalError, KeyError, ValueError, TypeError):
        return None


RIDE_SQL = ("SELECT activity_id, date_local, start_time_utc, duration_s, avg_power_w, np_w, trimp_banister,"
            " intensity_factor, avg_hr, avg_hr_stream, stream_activity_id FROM derived_session_features"
            " WHERE sport='ride' AND start_time_utc IS NOT NULL AND duration_s >= ?")


def _rows(connection: sqlite3.Connection, extra: str, args: tuple) -> list[tuple]:
    try:
        return [tuple(r) for r in connection.execute(RIDE_SQL + extra, (MIN_RIDE_S, *args))]
    except sqlite3.OperationalError:
        return []


def _analyse(row: tuple, data: list[tuple[float, float, str]], times: list[float], windows: list[tuple[float, float]],
             interval_s: float, meals: list[float], hr_max: float | None, tz: str) -> tuple[dict, list] | None:
    aid, day, start_utc, duration, avg_power, np_w, trimp, factor, avg_hr, avg_hr_stream, _ = row
    start = _epoch(start_utc)
    if start is None or not duration:
        return None
    end = start + float(duration)
    i, j = bisect.bisect_left(times, start - PRE_S), bisect.bisect_right(times, end + POST_S)
    points = [((times[k] - start) / 60, data[k][1]) for k in range(i, j)]
    minutes = float(duration) / 60
    group, basis = intensity_group(factor, avg_hr or avg_hr_stream, hr_max)
    item = {"activity_id": aid, "date": day, "start_time_utc": start_utc,
            "start_local": datetime.fromtimestamp(start, ZoneInfo(tz)).strftime("%H:%M"),
            "minutes": round(minutes), "intensity_factor": factor, "avg_power_w": None if avg_power is None else round(avg_power),
            "np_w": None if np_w is None else round(np_w), "trimp": None if trimp is None else round(trimp),
            "duration_group": duration_group(minutes), "intensity_group": group, "intensity_basis": basis,
            "fasting": fasting_state(start, meals),
            "sensor_start": any(a < end + POST_S and start - PRE_S < b for a, b in windows),
            "carb_guidance": fueling_guidance(minutes, factor),
            **ride_metrics(points, minutes, interval_s / 60)}
    return item, points


def ride_streams(connection: sqlite3.Connection, stream_activity_id: int | None) -> dict[str, dict[int, float]]:
    if stream_activity_id is None:
        return {}
    try:
        meta = [tuple(r) for r in connection.execute(
            "SELECT id, stream_name, time_basis, length(values_json) FROM activity_streams WHERE activity_id=?"
            " AND stream_name IN ('timestamp','time','heart_rate','heartrate','power','watts')", (stream_activity_id,))]
        choice = choose_axis(meta)
        return load_grids(connection, choice[1]) if choice else {}
    except (sqlite3.OperationalError, ValueError, TypeError, KeyError, json.JSONDecodeError):
        return {}


def power_series(grid: dict[int, float], start: float) -> list[dict[str, Any]]:
    """1-minute mean power on the ride time axis."""
    buckets: dict[int, list[float]] = {}
    for second, value in grid.items():
        buckets.setdefault(int((second - start) // 60), []).append(value)
    return [{"minute": m, "watts": round(statistics.fmean(v))} for m, v in sorted(buckets.items())]


def add_fade(item: dict[str, Any], grids: dict[str, dict[int, float]], start: float, end: float) -> None:
    power = fade(grids.get("power", {}), start, end)
    item["second_half_power_pct"] = power
    item["second_half_hr_pct"] = fade(grids.get("hr", {}), start, end)
    normal = item["covered"] and item["during_min"] is not None and item["during_min"] >= round(LOW_MG_DL, 1)
    item["faded_with_normal_glucose"] = None if power is None or not normal else power <= -FADE_PCT


def ride_glucose(connection: sqlite3.Connection, activity_id: int, meals_path: Path | None = None,
                 tz: str = "Asia/Hong_Kong") -> dict[str, Any] | None:
    """None when the id is not a ride the hub knows. Any member id of the same session is accepted."""
    rows = _rows(connection, " AND activity_id=?", (activity_id,))
    if not rows:
        rows = _rows(connection, " AND group_id IN (SELECT group_id FROM canonical_activity_members WHERE activity_id=?)"
                     " ORDER BY activity_id", (activity_id,))
    if not rows:
        return None
    row = rows[0]
    start = _epoch(row[2])
    if start is None:
        return None
    since = datetime.fromtimestamp(start - PRE_S - 2 * 86400, timezone.utc)
    until = datetime.fromtimestamp(start + max(float(row[3]) + POST_S, 86400) + 60, timezone.utc)
    data = readings(connection, since, until)
    times = [r[0] for r in data]
    interval = nominal_interval_s(times) or 300.0
    item, points = _analyse(row, data, times, sensor_start_windows(data), interval,
                            load_meals(meals_path, tz), _hr_max(connection), tz)
    grids = ride_streams(connection, row[10])
    end = start + float(row[3])
    add_fade(item, grids, start, end)
    item["evening"] = evening_glucose(data, times, start, tz)
    item["intake"] = intake_comparison(start, end, load_intake(meals_path, tz), item["carb_guidance"])
    power = power_series(grids.get("power", {}), start)
    return {"algorithm": FUELING_ALGORITHM, "evidence_level": EVIDENCE, "unit": "mg/dL", "ride": item,
            "glucose": [{"minute": round(m, 1), "mg_dl": round(v, 1)} for m, v in points],
            "gaps": [{"from_minute": round((g["from"] - start) / 60), "to_minute": round((g["to"] - start) / 60), "minutes": g["minutes"],
                      "kind": g["kind"]} for g in gaps(times, start - PRE_S, min(end + POST_S, datetime.now(timezone.utc).timestamp()))],
            "power": power, "low_threshold_mg_dl": round(LOW_MG_DL, 1), "notice": FIXED_NOTICE, "note": NOTE}


def _median(values: list) -> float | None:
    present = [v for v in values if v is not None]
    return round(statistics.median(present), 2) if present else None


def summarise(rides: list[dict]) -> list[dict[str, Any]]:
    groups: dict[tuple[str, str], list[dict]] = {}
    for r in rides:
        if r["covered"] and not r["sensor_start"]:
            groups.setdefault((r["duration_group"], r["intensity_group"]), []).append(r)
    out = []
    for (duration, intensity), members in sorted(groups.items()):
        entry: dict[str, Any] = {"duration_group": duration, "intensity_group": intensity, "n": len(members),
                                 "assessed": len(members) >= MIN_GROUP,
                                 "rides": [r["activity_id"] for r in members]}
        if entry["assessed"]:
            with_pre = [r for r in members if r["pre_value"] is not None]
            drops = [r for r in with_pre if r["onset_minute"] is not None]
            lows = [r for r in members if r["low_minutes"] or r["post_low_minutes"]]
            entry.update(
                median_pre=_median([r["pre_value"] for r in members]),
                median_during_min=_median([r["during_min"] for r in members]),
                median_fall_rate=_median([r["fall_rate"] for r in members]),
                rides_with_pre=len(with_pre), rides_with_drop=len(drops),
                median_onset_minute=_median([r["onset_minute"] for r in drops]),
                rides_with_low=len(lows),
                median_rebound_peak=_median([r["rebound_peak"] for r in members]),
                median_evening_cv_pct=_median([(r.get("evening") or {}).get("cv_pct") for r in members]),
                rides_faded_with_normal_glucose=sum(r.get("faded_with_normal_glucose") is True for r in members),
                carbs=fueling_guidance(statistics.median(r["minutes"] for r in members),
                                       _median([r.get("intensity_factor") for r in members])))
        out.append(entry)
    return out


def fueling_summary(connection: sqlite3.Connection, today: date, days: int = 180,
                    meals_path: Path | None = None, tz: str = "Asia/Hong_Kong") -> dict[str, Any]:
    first = today - timedelta(days=days - 1)
    rows = _rows(connection, " AND date_local BETWEEN ? AND ? ORDER BY start_time_utc",
                 (first.isoformat(), today.isoformat()))
    out: dict[str, Any] = {"algorithm": FUELING_ALGORITHM, "evidence_level": EVIDENCE, "unit": "mg/dL", "days": days,
                           "min_group_rides": MIN_GROUP, "rides_total": len(rows), "rides_covered": 0,
                           "groups": [], "rides": [], "notice": FIXED_NOTICE, "note": NOTE}
    if not rows:
        return out
    zone = ZoneInfo(tz)
    since = datetime.combine(first - timedelta(days=3), datetime.min.time(), zone)
    until = datetime.combine(today + timedelta(days=2), datetime.min.time(), zone)
    data = readings(connection, since, until)
    times = [r[0] for r in data]
    windows, interval = sensor_start_windows(data), nominal_interval_s(times) or 300.0
    meals, hr_max = load_meals(meals_path, tz), _hr_max(connection)
    intake = load_intake(meals_path, tz)
    for row in rows:
        got = _analyse(row, data, times, windows, interval, meals, hr_max, tz)
        if got and got[1]:
            item, start = got[0], _epoch(row[2])
            end = start + float(row[3])
            add_fade(item, ride_streams(connection, row[10]), start, end)
            item["evening"] = evening_glucose(data, times, start, tz)
            item["intake"] = intake_comparison(start, end, intake, item["carb_guidance"])
            out["rides"].append(item)
    out["rides_covered"] = sum(r["covered"] for r in out["rides"])
    out["groups"] = summarise(out["rides"])
    return out

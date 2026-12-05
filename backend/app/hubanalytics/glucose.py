"""CGM pattern analysis (descriptive only, no diagnosis), computed on request from L1 HealthKit readings.

  agp        Ambulatory Glucose Profile: for each local hour of day, the 5/25/50/75/95th percentiles of
             all readings in the window (Battelino et al. 2019 recommend the AGP for CGM reports).
  nights     per night, readings from 00:00 to 06:00 local: n, mean, min, % < 70 and % < 54 mg/dL
             (the consensus "night-time" window).
  exercise   per ride/run with glucose coverage: mean of the 30 min before the start, min and last
             value during the session, and the min / time-to-min over the 2 h after the end.
Readings within 24 h of a sensor start (first reading or after a >= 3 h gap) are marked
sensor_start=true on nights and sessions they touch, because new-sensor lows are often biased.
"""
from __future__ import annotations

import bisect
import sqlite3
import statistics
from collections import defaultdict
from datetime import date, datetime, timedelta, timezone
from typing import Any
from zoneinfo import ZoneInfo

from .core import percentile
from .features import nominal_interval_s
from .features import merge_cgm_sources
from .l2 import HK_GLUCOSE, SENSOR_GAP_S, healthkit_current_bodies, nightscout_readings

GLUCOSE_ALGORITHM = "cgm-patterns-v1"


def readings(connection: sqlite3.Connection, since: datetime, until: datetime,
             marks: dict | None = None, stats: dict | None = None) -> list[tuple[float, float, str]]:
    """The one glucose series every consumer reads: [(epoch, mg/dL, source label)] sorted, HealthKit and Nightscout
    copies of the same CGM merged without duplicates (features.merge_cgm_sources). The label lists the sources used;
    `marks` receives each reading's sources. Raw tables are only read."""
    by_source: dict[str, list[tuple[float, float]]] = defaultdict(list)
    lo, hi = since.timestamp(), until.timestamp()
    for _, body in healthkit_current_bodies(connection, [HK_GLUCOSE]):
        t, v = body.get("start"), body.get("value")
        if isinstance(t, (int, float)) and isinstance(v, (int, float)) and lo <= t < hi and 10 <= v <= 600:
            by_source["healthkit:" + ((body.get("source") or {}).get("bundle") or "unknown")].append((float(t), float(v)))
    for t, v, device in nightscout_readings(connection, lo, hi):
        by_source[f"nightscout:{device}"].append((t, v))
    merged, used = merge_cgm_sources(dict(by_source), marks=marks, stats=stats)
    label = "+".join(used)
    return [(t, v, label) for t, v in merged]


NORMAL_GAP_S = 450           # up to this between readings is ordinary spacing
SHORT_GAP_S = 1200           # longer gaps up to this are only joined by a dashed line on charts
STALE_SOURCE_H = 6
SOURCE_LABELS = {"nightscout": "Nightscout", "healthkit": "Apple 健康血糖"}


def gaps(times: list[float], start: float, end: float) -> list[dict[str, Any]]:
    """Holes inside [start, end]: "interpolated" (a display-only dashed join, at most SHORT_GAP_S) or "missing".
    Nothing is filled in: no figure is computed from either."""
    inside = [t for t in times if start <= t <= end]
    out = []
    for a, b in zip([start, *inside], [*inside, end]):
        if b - a <= NORMAL_GAP_S:
            continue
        between_readings = a in inside and b in inside
        kind = "interpolated" if between_readings and b - a <= SHORT_GAP_S else "missing"
        if kind == "missing" and b - a <= SHORT_GAP_S:
            continue                          # a short ragged edge of the window is not a disconnection
        out.append({"from": a, "to": b, "minutes": round((b - a) / 60), "kind": kind})
    return out


def stale_sources(connection: sqlite3.Connection, now: datetime) -> list[dict[str, Any]]:
    """Sources that have delivered before and nothing newer for more than STALE_SOURCE_H hours."""
    newest: dict[str, float] = {}
    stored = nightscout_readings(connection)
    if stored:
        newest["nightscout"] = stored[-1][0]
    for _, body in healthkit_current_bodies(connection, [HK_GLUCOSE]):
        t = body.get("start")
        if isinstance(t, (int, float)) and t > newest.get("healthkit", 0):
            newest["healthkit"] = float(t)
    out = []
    for family, t in sorted(newest.items()):
        hours = (now.timestamp() - t) / 3600
        if hours > STALE_SOURCE_H:
            out.append({"source": family, "label": SOURCE_LABELS[family], "hours": int(hours),
                        "newest_at": datetime.fromtimestamp(t, timezone.utc).isoformat().replace("+00:00", "Z"),
                        "message": f"{SOURCE_LABELS[family]} 已 {int(hours)} 小时没有新数据"})
    return out


def sensor_start_windows(all_readings: list[tuple[float, float, str]]) -> list[tuple[float, float]]:
    windows, previous = [], None
    for t, _, _ in all_readings:
        if previous is None or t - previous >= SENSOR_GAP_S:
            windows.append((t, t + 86400))
        previous = t
    return windows


def _touches(windows, start: float, end: float) -> bool:
    return any(a < end and start < b for a, b in windows)


def glucose_patterns(connection: sqlite3.Connection, today: date, days: int = 14,
                     tz: str = "Asia/Hong_Kong") -> dict[str, Any]:
    zone = ZoneInfo(tz)
    until = datetime.combine(today + timedelta(days=1), datetime.min.time(), zone)
    since = until - timedelta(days=days)
    # read 2 extra days so sensor starts just before the window are recognised
    data = readings(connection, since - timedelta(days=2), until)
    windows = sensor_start_windows(data)
    data = [r for r in data if r[0] >= since.timestamp()]
    out: dict[str, Any] = {"algorithm": GLUCOSE_ALGORITHM, "days": days, "unit": "mg/dL", "timezone": tz,
                           "readings": len(data), "source": data[0][2] if data else None}
    if not data:
        return {**out, "agp": [], "nights": [], "exercise": []}

    hours: dict[int, list[float]] = defaultdict(list)
    nights: dict[date, list[tuple[float, float]]] = defaultdict(list)
    for t, v, _ in data:
        local = datetime.fromtimestamp(t, zone)
        hours[local.hour].append(v)
        if local.hour < 6:
            nights[local.date()].append((t, v))
    out["agp"] = [{"hour": h, "n": len(vals), **dict(zip(("p5", "p25", "p50", "p75", "p95"),
                                                           (round(percentile(vals, q)) for q in (0.05, 0.25, 0.5, 0.75, 0.95))))}
                  for h, vals in sorted(hours.items()) if len(vals) >= 10]
    out["nights"] = []
    for night, pts in sorted(nights.items()):
        vals = [v for _, v in pts]
        start = datetime.combine(night, datetime.min.time(), zone).timestamp()
        out["nights"].append({"date": night.isoformat(), "n": len(vals), "mean": round(statistics.fmean(vals)),
                              "min": round(min(vals)), "pct_below_70": round(100 * sum(v < 70 for v in vals) / len(vals), 1),
                              "pct_below_54": round(100 * sum(v < 54 for v in vals) / len(vals), 1),
                              "sensor_start": _touches(windows, start, start + 6 * 3600)})

    out["exercise"] = []
    try:
        sessions = connection.execute(
            "SELECT date_local, sport, start_time_utc, duration_s, trimp_banister FROM derived_session_features"
            " WHERE sport IN ('ride','run') AND start_time_utc IS NOT NULL AND duration_s > 600 AND date_local >= ?"
            " ORDER BY start_time_utc", ((today - timedelta(days=days - 1)).isoformat(),)).fetchall()
    except sqlite3.OperationalError:
        sessions = []
    times = [t for t, _, _ in data]
    for day, sport, start_utc, duration, trimp in sessions:
        try:
            s0 = datetime.fromisoformat(str(start_utc).replace("Z", "+00:00"))
        except ValueError:
            continue
        if s0.tzinfo is None:
            s0 = s0.replace(tzinfo=timezone.utc)
        s, e = s0.timestamp(), s0.timestamp() + float(duration)

        def between(a: float, b: float) -> list[tuple[float, float]]:
            i, j = bisect.bisect_left(times, a), bisect.bisect_left(times, b)
            return [(data[k][0], data[k][1]) for k in range(i, j)]

        pre, during, post = between(s - 1800, s), between(s, e), between(e, e + 7200)
        if len(during) < max(3, (e - s) / 900):          # need at least one reading per 15 min
            continue
        item: dict[str, Any] = {"date": day, "sport": sport, "minutes": round((e - s) / 60),
                                "trimp": None if trimp is None else round(trimp),
                                "pre_30min_mean": round(statistics.fmean(v for _, v in pre)) if pre else None,
                                "during_min": round(min(v for _, v in during)), "during_mean": round(statistics.fmean(v for _, v in during)),
                                "end_value": round(during[-1][1]),
                                "sensor_start": _touches(windows, s - 1800, e + 7200)}
        if post:
            t_min, v_min = min(post, key=lambda p: p[1])
            item.update(post_2h_min=round(v_min), post_min_after_minutes=round((t_min - e) / 60),
                        post_2h_mean=round(statistics.fmean(v for _, v in post)))
        if item["pre_30min_mean"] is not None:
            item["change_start_to_end"] = item["end_value"] - item["pre_30min_mean"]
        out["exercise"].append(item)
    out["note"] = ("Descriptive patterns only; not a diagnosis. sensor_start=true marks the first 24 h of a CGM sensor, "
                   "when readings (especially lows) are less reliable.")
    return out


def _trend(points: list[tuple[float, float]], now_t: float) -> float | None:
    """Least-squares slope (mg/dL per minute) over readings in the last 15 min; needs >= 3 points."""
    recent = [(t, v) for t, v in points if points and t >= points[-1][0] - 900]
    if len(recent) < 3:
        return None
    mt = statistics.fmean(t for t, _ in recent)
    mv = statistics.fmean(v for _, v in recent)
    den = sum((t - mt) ** 2 for t, _ in recent)
    if den == 0:
        return None
    return sum((t - mt) * (v - mv) for t, v in recent) / den * 60.0


def glucose_readings(connection: sqlite3.Connection, hours: int = 24, now: datetime | None = None) -> dict[str, Any]:
    """Individual readings for charts: newest snapshot per sample, deletions excluded, one source."""
    now = now or datetime.now(timezone.utc)
    since = now - timedelta(hours=hours)
    marks: dict = {}
    data = readings(connection, since - timedelta(days=2), now + timedelta(minutes=5), marks=marks)
    windows = sensor_start_windows(data)
    data = [r for r in data if r[0] >= since.timestamp()]
    items = [{"t": datetime.fromtimestamp(t, timezone.utc).isoformat().replace("+00:00", "Z"), "mg_dl": round(v, 1),
              "sources": sorted({label.split(":")[0] for label in marks.get(t, [])}),
              **({"sensor_start": True} if _touches(windows, t, t + 1) else {})} for t, v, _ in data]
    latest = None
    if data:
        t, v, _ = data[-1]
        slope = _trend([(a, b) for a, b, _ in data], now.timestamp())
        latest = {"t": items[-1]["t"], "mg_dl": round(v, 1), "age_minutes": round((now.timestamp() - t) / 60),
                  "trend_mg_dl_per_min": None if slope is None else round(slope, 2),
                  "sensor_start": _touches(windows, t, t + 1)}
    return {"algorithm": GLUCOSE_ALGORITHM, "unit": "mg/dL", "hours": hours, "source": data[0][2] if data else None,
            "latest": latest, "items": items, "stale_sources": stale_sources(connection, now),
            "note": "trend = least-squares slope of the last 15 min (>= 3 readings). sensor_start marks the first 24 h of a sensor."}


def glucose_agp(connection: sqlite3.Connection, today: date, days: int = 14, tz: str = "Asia/Hong_Kong") -> dict[str, Any]:
    """AGP in 96 x 15-min bins of the local day: p5/p25/p50/p75/p95 and n, plus coverage."""
    zone = ZoneInfo(tz)
    until = datetime.combine(today + timedelta(days=1), datetime.min.time(), zone)
    since = until - timedelta(days=days)
    data = readings(connection, since, until)
    bins: dict[int, list[float]] = defaultdict(list)
    used_days = set()
    for t, v, _ in data:
        local = datetime.fromtimestamp(t, zone)
        bins[(local.hour * 60 + local.minute) // 15].append(v)
        used_days.add(local.date())
    interval = nominal_interval_s([t for t, _, _ in data]) if data else None
    expected = days * 86400 / interval if interval else None
    items = []
    for b in range(96):
        vals = bins.get(b, [])
        row = {"bin": b, "start": f"{b // 4:02d}:{(b % 4) * 15:02d}", "n": len(vals)}
        if len(vals) >= 5:
            row.update({k: round(percentile(vals, q)) for k, q in
                        (("p5", 0.05), ("p25", 0.25), ("p50", 0.5), ("p75", 0.75), ("p95", 0.95))})
        items.append(row)
    return {"algorithm": GLUCOSE_ALGORITHM, "unit": "mg/dL", "timezone": tz, "days": days, "days_with_data": len(used_days),
            "readings": len(data), "coverage": None if not expected else round(min(1.0, len(data) / expected), 3),
            "source": data[0][2] if data else None, "items": items,
            "note": "Bins with fewer than 5 readings carry n only. Battelino et al. 2019 recommend >= 14 days with >= 70 % coverage."}

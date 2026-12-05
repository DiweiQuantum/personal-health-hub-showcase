"""HealthKit workouts as a load source (2026-11-24).

Garmin / intervals.icu / Strava sessions stay the canonical list. A HealthKit workout (Apple Watch) is added
to the daily load only when no canonical session covers the same time, so a ride recorded by both Garmin and
the Watch is counted once. Banister TRIMP from the workout's average heart rate, same parameters as the rest.
"""
from __future__ import annotations

import sqlite3
from datetime import date, datetime, timedelta, timezone
from typing import Any
from zoneinfo import ZoneInfo

from .core import banister_trimp

WORKOUT_TYPE = "HKWorkoutTypeIdentifier"
MIN_DURATION_S = 300
OVERLAP_FRACTION = 0.5


def _parse_utc(value: Any) -> datetime | None:
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)


def _covered(start: datetime, end: datetime, duration: float, sessions: list[dict]) -> bool:
    for s in sessions:
        s_start = _parse_utc(s.get("start_time_utc"))
        s_dur = s.get("duration_s") or 0
        if s_start is None:
            # no clock time on the canonical session: same local day and similar length counts as the same session
            if s.get("date_local") == start.astimezone(timezone.utc).date().isoformat() and s_dur and \
                    abs(s_dur - duration) <= 0.25 * max(s_dur, duration):
                return True
            continue
        s_end = s_start + timedelta(seconds=s_dur)
        overlap = (min(end, s_end) - max(start, s_start)).total_seconds()
        if overlap >= OVERLAP_FRACTION * min(duration, s_dur or duration):
            return True
    return False


def healthkit_extra_sessions(connection: sqlite3.Connection, sessions: list[dict], today: date,
                             default_tz: str = "Asia/Singapore") -> list[dict[str, Any]]:
    from .l2 import healthkit_current_bodies  # late import: l2 pulls in much more
    out = []
    for _typ, body in healthkit_current_bodies(connection, [WORKOUT_TYPE]):
        attrs = body.get("attributes") or {}
        start_epoch, end_epoch = body.get("start"), body.get("end")
        duration = attrs.get("durationSeconds") or (end_epoch - start_epoch if start_epoch and end_epoch else None)
        if body.get("deleted") or not start_epoch or not duration or duration < MIN_DURATION_S:
            continue
        start = datetime.fromtimestamp(start_epoch, timezone.utc)
        end = start + timedelta(seconds=float(end_epoch - start_epoch if end_epoch else duration))
        try:
            local_day = start.astimezone(ZoneInfo(body.get("timezone") or default_tz)).date()
        except Exception:
            local_day = start.astimezone(ZoneInfo(default_tz)).date()
        if local_day > today or _covered(start, end, float(duration), sessions):
            continue
        out.append({"date_local": local_day.isoformat(), "start_time_utc": start.isoformat(), "duration_s": float(duration),
                    "average_hr_bpm": attrs.get("HKQuantityTypeIdentifierHeartRate.average"),
                    "max_hr_bpm": attrs.get("HKQuantityTypeIdentifierHeartRate.maximum"),
                    "activity_type": f"hk_{attrs.get('activityType')}", "source_system": "healthkit",
                    "healthkit_id": body.get("id")})
    return out


def extra_trimp(extra: dict[str, Any], params: dict[str, Any]) -> float | None:
    return banister_trimp(extra.get("duration_s"), extra.get("average_hr_bpm"), params.get("hr_rest"),
                          params.get("hr_max"), params.get("k", 1.92))

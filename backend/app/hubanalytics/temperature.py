"""Temperature correction of heart rate for same-route comparisons (custom_unvalidated).

adjusted HR = average HR - HR_PER_DEG * max(0, temperature - REFERENCE_C)

HR_PER_DEG is an ASSUMED round figure（假设值、待个人数据校准）, not a published or fitted coefficient: heat raises heart rate at a
given power (cardiovascular drift; Coyle & Gonzalez-Alonso 2001, Exerc Sport Sci Rev 29:88), but the size
differs between people and with humidity, hydration and acclimatisation. Device temperature also reads high
in direct sun. Both numbers can be changed with the environment variables below. Raw and adjusted values are
always shown together; nothing below the reference temperature is corrected.
"""
from __future__ import annotations

import math
import os
import sqlite3
from typing import Any

TEMPERATURE_ALGORITHM = "route-temperature-v1"
EVIDENCE = "custom_unvalidated"
REFERENCE_C = 20.0
HR_PER_DEG = 0.6          # bpm per degC above the reference. 假设值、待个人数据校准
ASSUMPTION_LABEL = "假设值、待个人数据校准"


def _setting(name: str, default: float, low: float, high: float) -> float:
    try:
        value = float(os.environ.get(name, default))
    except ValueError:
        return default
    return value if math.isfinite(value) and low <= value <= high else default


def coefficients() -> dict[str, Any]:
    return {"reference_c": _setting("PERSONAL_HEALTH_HUB_TEMP_REFERENCE_C", REFERENCE_C, 0, 35),
            "bpm_per_deg": _setting("PERSONAL_HEALTH_HUB_HR_PER_DEG", HR_PER_DEG, 0, 3),
            "basis": "assumed_not_fitted", "label": ASSUMPTION_LABEL}


def adjust_hr(avg_hr: float | None, temperature_c: float | None, coeff: dict | None = None) -> float | None:
    if avg_hr is None or temperature_c is None:
        return None
    coeff = coeff or coefficients()
    return round(avg_hr - coeff["bpm_per_deg"] * max(0.0, temperature_c - coeff["reference_c"]), 1)


def route_temperatures(connection: sqlite3.Connection, route_id: int, limit: int = 50) -> dict[str, Any] | None:
    """Members of one route (derived route_members) with raw and adjusted HR; None if the route is unknown."""
    try:
        rows = connection.execute(
            "SELECT activity_id, date_local, duration_s, avg_power_w, avg_hr_bpm, temperature_c FROM route_members"
            " WHERE route_id=? ORDER BY date_local DESC, start_time_utc DESC LIMIT ?", (route_id, limit)).fetchall()
    except sqlite3.OperationalError:
        return None
    if not rows:
        return None
    coeff = coefficients()
    items = [{"activity_id": r[0], "date": r[1], "duration_s": r[2], "avg_power_w": r[3], "avg_hr_bpm": r[4],
              "temperature_c": None if r[5] is None else round(r[5], 1), "avg_hr_adjusted_bpm": adjust_hr(r[4], r[5], coeff)}
             for r in rows]
    return {"algorithm": TEMPERATURE_ALGORITHM, "evidence_level": EVIDENCE, "route_id": route_id, "coefficients": coeff,
            "items": items, "note": f"修正心率用的系数是{ASSUMPTION_LABEL}，请和原始心率一起看。"}

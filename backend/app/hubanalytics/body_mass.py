"""Function A: HealthKit body-mass trend and dated power-to-mass context.

This is an audit candidate, not a medical or performance prescription.  HealthKit values
are normalized only from declared units; source and original value are retained.  EWMA is
calendar-date aware and each dated FTP/power lookup is strictly as-of that date.
"""
from __future__ import annotations

import json
import math
import sqlite3
from bisect import bisect_right
from datetime import date, timedelta
from itertools import groupby
from statistics import median
from typing import Any, Iterable, Mapping

from ..checkin import today_hkt
from .heart_zones import healthkit_quantity_rows

ALGORITHM = "body-mass-trend-v1"
EVIDENCE_LEVEL = "custom_unvalidated"
HALF_LIFE_DAYS = 10.0


def _date(value: Any) -> date:
    return date.fromisoformat(str(value)[:10])


def _num(value: Any) -> float | None:
    return float(value) if isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(float(value)) else None


def normalize_healthkit_mass(value: Any, unit: str) -> float:
    """Normalize HealthKit body mass to kg while preserving no implicit unit guessing."""
    number = _num(value)
    if number is None or number <= 0:
        raise ValueError("body_mass_value_must_be_positive")
    unit_norm = str(unit).strip().lower()
    if unit_norm in {"kg", "kilogram", "kilograms"}:
        return number
    if unit_norm in {"lb", "lbs", "pound", "pounds"}:
        return number * 0.45359237
    raise ValueError("unsupported_body_mass_unit")


def _mass_row(row: Mapping[str, Any]) -> dict[str, Any]:
    unit = row.get("unit", row.get("units"))
    original = _num(row.get("value", row.get("mass")))
    if original is None or unit is None:
        raise ValueError("body_mass_requires_value_and_unit")
    return {"date": _date(row.get("date", row.get("date_local", row.get("start")))),
            "original_value": original, "original_unit": str(unit), "kg": normalize_healthkit_mass(original, str(unit)),
            "source": str(row.get("source", row.get("source_system", "HealthKit")))}


def _ewma(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    state: float | None = None
    previous: date | None = None
    out = []
    for day, batch in groupby(sorted(rows, key=lambda r: (r["date"], r["source"], r["kg"])), key=lambda r: r["date"]):
        daily = list(batch)
        central = median(r["kg"] for r in daily)
        gap = (day - previous).days if previous else 0
        alpha = -math.expm1(-math.log(2.0) * gap / HALF_LIFE_DAYS)
        state = central if state is None else state + alpha * (central - state)
        sources = sorted({r["source"] for r in daily})
        out.extend({**row, "ewma_kg": state, "trend_kg": state, "gap_days": gap, "trend_sources": sources} for row in daily)
        previous = day
    return out


def _asof(rows: Iterable[Mapping[str, Any]], day: date) -> Mapping[str, Any] | None:
    eligible = []
    for i, row in enumerate(rows):
        try:
            start = _date(row.get("effective_from", row.get("date")))
            stop = _date(row["effective_to"]) if row.get("effective_to") is not None else date.max
        except (TypeError, ValueError):
            continue
        if start <= day < stop and row.get("confirmed") is True and (ftp := _num(row.get("ftp_w"))) is not None and ftp > 0:
            eligible.append((start, i, row))
    return max(eligible)[2] if eligible else None


def build_body_mass(records: Iterable[Mapping[str, Any]], *, ftp_records: Iterable[Mapping[str, Any]] = (),
                    power_records: Iterable[Mapping[str, Any]] = (), as_of: date | None = None,
                    window_days: int = 90) -> dict[str, Any]:
    """Build original + 10-day date-aware EWMA mass and no-lookahead power/kg series.

    FTP records use ``date``/``effective_from`` and ``ftp_w``. Power records use
    ``date`` plus ``best_5min_w`` and/or ``best_20min_w``.  All lookups are <= the
    effort date; ``window_days`` is an explicit inclusive date window ending at as_of.
    """
    if window_days <= 0:
        raise ValueError("window_days_must_be_positive")
    rows = _ewma([_mass_row(r) for r in records])
    end = as_of or (rows[-1]["date"] if rows else today_hkt())
    start = end - timedelta(days=window_days - 1)
    mass_dates = [r["date"] for r in rows]
    ftp = list(ftp_records)
    efforts = sorted(power_records, key=lambda r: str(r.get("date")))
    # FTP is its own dated series.  Keep a current FTP observation even when no
    # power stream produced a session effort, so FTP W/kg does not disappear.
    if _asof(ftp, end) is not None and not any(_date(effort.get("date")) == end for effort in efforts):
        efforts.append({"date": end.isoformat()})
        efforts.sort(key=lambda r: _date(r.get("date")))
    powerkg = []
    for effort in efforts:
        day = _date(effort.get("date"))
        if not start <= day <= end:
            continue
        i = bisect_right(mass_dates, day) - 1
        if i < 0:
            continue
        mass = rows[i]
        confirmed = _asof(ftp, day)
        item = {"date": day.isoformat(), "mass_date": mass["date"].isoformat(), "mass_kg": mass["ewma_kg"],
                "mass_trend_kg": mass["ewma_kg"], "mass_source": ", ".join(mass["trend_sources"]),
                "ftp_w": None, "ftp_source": None, "ftp_confirmed": False,
                "best_5min_w": _num(effort.get("best_5min_w")), "best_20min_w": _num(effort.get("best_20min_w"))}
        if confirmed:
            item.update(ftp_w=float(confirmed["ftp_w"]), ftp_source=confirmed.get("source", "confirmed"), ftp_confirmed=True)
        for field in ("ftp_w", "best_5min_w", "best_20min_w"):
            value = item[field]
            if value is not None and value < 0:
                item[field] = value = None
            item[f"{field}_per_kg"] = value / mass["ewma_kg"] if value is not None else None
        powerkg.append(item)
    return {"algorithm": ALGORITHM, "version": ALGORITHM, "evidence_level": EVIDENCE_LEVEL,
            "units": {"original_mass": "source_declared", "mass_kg": "kg", "power": "W", "power_per_mass": "W/kg"},
            "ewma_half_life_days": HALF_LIFE_DAYS, "window": {"start": start.isoformat(), "end": end.isoformat(), "days": window_days},
            "mass": [{**r, "date": r["date"].isoformat()} for r in rows if start <= r["date"] <= end], "power_to_mass": powerkg}


def register_body_mass_routes(app: Any, connection: sqlite3.Connection, read_auth: list) -> None:
    """Register an authenticated, standalone GET route without changing app registration."""
    from fastapi import HTTPException, Query

    if not read_auth:
        raise ValueError("body_mass_authentication_required")

    @app.get("/api/analytics/body-mass", dependencies=read_auth)
    def body_mass(days: int = Query(90, ge=1, le=3660), day: str | None = Query(None)) -> dict[str, Any]:
        try:
            end = date.fromisoformat(day) if day else today_hkt()
            if not date(1900, 1, 1) <= end <= today_hkt():
                raise ValueError("invalid_day")
        except ValueError:
            raise HTTPException(422, "invalid_day") from None
        records = []
        for local, value, unit, source in healthkit_quantity_rows(connection, "BodyMass"):
            if local <= end:
                try:
                    normalize_healthkit_mass(value, unit)
                except ValueError:
                    continue
                records.append({"date": local, "value": value, "unit": unit, "source": source})
        ftp = []
        # Only the user-managed ftp_w setting counts, not imported intervals_* reference settings.
        for start, stop, blob, source in connection.execute(
            "SELECT effective_from,effective_to,value_json,source_system FROM athlete_settings_history "
            "WHERE setting_name='ftp_w' AND effective_from<=? ORDER BY effective_from,id", (end.isoformat(),)
        ):
            try:
                value = json.loads(blob)
            except (TypeError, ValueError):
                continue
            ftp.append({"effective_from": start, "effective_to": stop, "ftp_w": value, "source": source, "confirmed": True})
        powers = []
        if connection.execute("SELECT 1 FROM sqlite_master WHERE name='derived_session_features'").fetchone():
            for local, blob in connection.execute(
                "SELECT date_local,mmp_json FROM derived_session_features WHERE sport='ride' AND mmp_json IS NOT NULL "
                "AND date_local BETWEEN ? AND ? ORDER BY date_local,activity_id",
                ((end - timedelta(days=days - 1)).isoformat(), end.isoformat()),
            ):
                try:
                    efforts = json.loads(blob)
                except (TypeError, ValueError):
                    continue
                if isinstance(efforts, dict) and any(_num(efforts.get(w)) is not None for w in ("300", "1200")):
                    powers.append({"date": local, "best_5min_w": efforts.get("300"), "best_20min_w": efforts.get("1200")})
        return build_body_mass(records, ftp_records=ftp, power_records=powers, as_of=end, window_days=days)

# Audit-friendly callable names.
body_mass_trend = build_body_mass

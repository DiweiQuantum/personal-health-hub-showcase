"""Body deviation alerts (custom_unvalidated; a prompt to ease off, never a diagnosis).

Each day is compared with the personal baseline of the 28 days before it (never the day itself), robust
median / MAD as in scores.py, at least MIN_BASELINE values:
  resting_hr   Apple resting heart rate on every day (the P0 audit found the higher ride-day figures come from
               Apple's own records, not from mixing in the hub). On a training day (a session that day or the day
               before) Apple's figure is known to run high and a false push is costly, so the bar is higher:
               >= +10 bpm AND z >= 3 (both: with a very stable baseline z = 3 is only a few bpm), against >= +5 bpm OR
               z >= 2 otherwise (RHR_RULES). The recovery score and the
               coach keep their own rules: there resting HR is one weighted item or one brake among several.
  hrv          our nightly ln RMSSD when the night and its own baseline have it, else ln(Apple SDNN); flag when z <= -2
  respiration  flag when z >= 2
  wrist_temp   Apple sleeping wrist temperature; flag when >= +0.5 degC above the baseline median
Nothing is carried over from earlier days; a missing metric is listed in `missing`.

A day alerts when at least 2 metrics are flagged AND it is persistent (the previous day also had >= 2)
or marked today (a flagged |z| = 3 (the clip) or temperature >= +1.0 degC; resting HR >= +8 bpm or z = 3 on a
rest day; on a training day a flagged rise of >= +13 bpm).
  attention (注意): persistent or marked
  warning   (警示): persistent and (marked or >= 3 flags), or marked with >= 3 flags
An episode is a run of alert days with gaps of at most EPISODE_GAP_DAYS; it is notified once.
"""
from __future__ import annotations

import json
import math
import sqlite3
from datetime import date, datetime, timedelta, timezone
from typing import Any
from zoneinfo import ZoneInfo

from .hrv_beats import night_values
from .l2 import healthkit_current_bodies
from .scores import BASELINE_DAYS, MAD_FLOOR, MIN_BASELINE, _apple_sdnn, robust_z

ALERT_ALGORITHM = "body-alerts-v1"
EVIDENCE = "custom_unvalidated"
WRIST_TYPE = "HKQuantityTypeIdentifierAppleSleepingWristTemperature"
# resting HR: (flag delta bpm, flag z, both needed?, marked delta bpm, marked z or None). See the module docstring.
RHR_RULES = {"rest": (5.0, 2.0, False, 8.0, 3.0), "training": (10.0, 3.0, True, 13.0, None)}
TEMP_DELTA, TEMP_DELTA_MARKED = 0.5, 1.0
Z_FLAG, Z_MARKED = 2.0, 3.0
EPISODE_GAP_DAYS = 2
TEMP_MAD_FLOOR = 0.1
METRICS = ("resting_hr", "hrv", "respiration", "wrist_temp")
LEVEL_LABEL = {"attention": "注意", "warning": "警示"}

DDL = (
    """CREATE TABLE IF NOT EXISTS derived_alerts(
      date_local TEXT PRIMARY KEY, status TEXT NOT NULL, flags INTEGER NOT NULL, persistent INTEGER NOT NULL,
      marked INTEGER NOT NULL, reasons_json TEXT NOT NULL, metrics_json TEXT NOT NULL, missing_json TEXT NOT NULL,
      algorithm_version TEXT NOT NULL, evidence_level TEXT NOT NULL, computed_at TEXT NOT NULL)""",
    """CREATE TABLE IF NOT EXISTS alert_notifications(
      episode_start TEXT PRIMARY KEY, last_alert_date TEXT NOT NULL, level TEXT NOT NULL, notified_at TEXT NOT NULL)""",
)


def wrist_temperatures(connection: sqlite3.Connection, tz: str = "Asia/Hong_Kong") -> dict[date, float]:
    """Mean sleeping wrist temperature per night, keyed by the local date it ended."""
    values: dict[date, list[float]] = {}
    for _, body in healthkit_current_bodies(connection, [WRIST_TYPE]):
        end, v = body.get("end") or body.get("start"), body.get("value")
        if body.get("deleted") or not isinstance(end, (int, float)) or not isinstance(v, (int, float)) or not 25 <= v <= 43:
            continue
        try:
            zone = ZoneInfo(body.get("timezone") or tz)
        except Exception:
            zone = ZoneInfo(tz)
        values.setdefault(datetime.fromtimestamp(end, zone).date(), []).append(float(v))
    return {d: sum(v) / len(v) for d, v in values.items()}


def _value(metric: str, row: dict, temp: float | None) -> float | None:
    if metric == "resting_hr":
        return row.get("resting_hr")
    if metric == "hrv":
        value = _apple_sdnn(row)
        return math.log(value) if value else None
    if metric == "respiration":
        return row.get("respiration_rpm")
    return temp


def training_day(day: date, rows: dict[date, dict]) -> bool:
    return any(rows.get(d, {}).get("sessions") for d in (day, day - timedelta(days=1)))


def assess_day(day: date, rows: dict[date, dict], temps: dict[date, float]) -> dict[str, Any]:
    """Deviation of one day (no persistence yet)."""
    metrics: list[dict[str, Any]] = []
    missing: dict[str, str] = {}
    window = [day - timedelta(days=i) for i in range(1, BASELINE_DAYS + 1)]
    for name in METRICS:
        own = name == "hrv" and rows.get(day, {}).get("own_ln_rmssd") is not None and sum(
            rows.get(d, {}).get("own_ln_rmssd") is not None for d in window) >= MIN_BASELINE
        value = rows[day]["own_ln_rmssd"] if own else _value(name, rows.get(day, {}), temps.get(day))
        if not value:
            missing[name] = "no_value"
            continue
        history = [v for d in window if (v := rows.get(d, {}).get("own_ln_rmssd") if own else _value(name, rows.get(d, {}), temps.get(d)))]
        floor = {"resting_hr": MAD_FLOOR["resting_hr"], "hrv": MAD_FLOOR["hrv"],
                 "respiration": MAD_FLOOR["respiration"], "wrist_temp": TEMP_MAD_FLOOR}[name]
        got = robust_z(value, history, floor)
        if got is None:
            missing[name] = "baseline_insufficient"
            continue
        z, base = got
        delta = value - base
        rule = None
        if name == "resting_hr":
            rule = "training" if training_day(day, rows) else "rest"
            delta_flag, z_flag, both, delta_marked, z_marked = RHR_RULES[rule]
            flagged = (all if both else any)((delta >= delta_flag, z >= z_flag))
            marked = delta >= delta_marked or (z_marked is not None and z >= z_marked)
        elif name == "hrv":
            flagged, marked = z <= -Z_FLAG, z <= -Z_MARKED
            value, base = math.exp(value), math.exp(base)
            delta = value - base
        elif name == "respiration":
            flagged, marked = z >= Z_FLAG, z >= Z_MARKED
        else:
            flagged, marked = delta >= TEMP_DELTA, delta >= TEMP_DELTA_MARKED
        metrics.append({"name": name, "value": round(value, 2), "baseline": round(base, 2), "delta": round(delta, 2),
                        "z": round(z, 2), "baseline_n": len(history), "flagged": flagged, "marked": flagged and marked,
                        **({"rule": rule} if rule else {}),
                        **({"source": "heartbeat_rmssd" if own else "apple_sdnn"} if name == "hrv" else {})})
    flags = [m for m in metrics if m["flagged"]]
    return {"date": day.isoformat(), "flags": len(flags), "marked": any(m["marked"] for m in flags),
            "reasons": [reason_text(m) for m in flags], "metrics": metrics, "missing": missing,
            "evaluable": len(metrics)}


def reason_text(m: dict[str, Any]) -> str:
    if m["name"] == "resting_hr":
        return f"静息心率 {m['value']:.0f}，比平时高 {m['delta']:.0f} 次/分"
    if m["name"] == "hrv":
        label = "夜间 HRV（RMSSD）" if m.get("source") == "heartbeat_rmssd" else "HRV"
        return f"{label} {m['value']:.0f} ms，明显低于平时的 {m['baseline']:.0f} ms"
    if m["name"] == "respiration":
        return f"呼吸频率 {m['value']:.1f}，高于平时的 {m['baseline']:.1f} 次/分"
    return f"睡眠手腕温度比平时高 {m['delta']:.1f} ℃"


def level_of(flags: int, persistent: bool, marked: bool) -> str | None:
    if flags < 2 or not (persistent or marked):
        return None
    if (persistent and (marked or flags >= 3)) or (marked and flags >= 3):
        return "warning"
    return "attention"


def evaluate(day: date, rows: dict[date, dict], temps: dict[date, float]) -> dict[str, Any]:
    today = assess_day(day, rows, temps)
    persistent = today["flags"] >= 2 and assess_day(day - timedelta(days=1), rows, temps)["flags"] >= 2
    level = level_of(today["flags"], persistent, today["marked"])
    status = level or ("insufficient_data" if today["evaluable"] < 2 else "ok")
    return {**today, "persistent": persistent, "status": status}


def health_rows(connection: sqlite3.Connection) -> dict[date, dict]:
    try:
        cursor = connection.execute("SELECT date_local, sessions, resting_hr, hrv_sdnn_ms, respiration_rpm, sources_json"
                                    " FROM derived_daily_health")
    except sqlite3.OperationalError:
        return {}
    names = [c[0] for c in cursor.description]
    rows = {date.fromisoformat(r[0]): dict(zip(names, tuple(r))) for r in cursor}
    for night, value in night_values(connection).items():
        if night in rows:
            rows[night]["own_ln_rmssd"] = value
    return rows


def build_alerts(connection: sqlite3.Connection, today: date, days: int = 180,
                 computed_at: str | None = None) -> dict[str, Any]:
    """Recompute derived_alerts for the last `days` days. Writes only the two alert tables."""
    computed_at = computed_at or datetime.now(timezone.utc).isoformat()
    rows, temps = health_rows(connection), wrist_temperatures(connection)
    first = today - timedelta(days=days - 1)
    results = [evaluate(d, rows, temps) for d in (first + timedelta(days=i) for i in range(days)) if d in rows]
    with connection:
        for statement in DDL:
            connection.execute(statement)
        connection.execute("DELETE FROM derived_alerts WHERE date_local BETWEEN ? AND ?",
                           (first.isoformat(), today.isoformat()))
        connection.executemany(
            "INSERT INTO derived_alerts VALUES (?,?,?,?,?,?,?,?,?,?,?)",
            [(r["date"], r["status"], r["flags"], int(r["persistent"]), int(r["marked"]),
              json.dumps(r["reasons"], ensure_ascii=False), json.dumps(r["metrics"]), json.dumps(r["missing"]),
              ALERT_ALGORITHM, EVIDENCE, computed_at) for r in results])
    return {"algorithm": ALERT_ALGORITHM, "days": len(results),
            "alert_days": sum(r["status"] in LEVEL_LABEL for r in results)}


def read_alerts(connection: sqlite3.Connection, today: date, days: int) -> dict[str, Any] | None:
    """None when the job has never run."""
    try:
        rows = connection.execute(
            "SELECT date_local, status, flags, persistent, marked, reasons_json, metrics_json, missing_json, computed_at"
            " FROM derived_alerts WHERE date_local BETWEEN ? AND ? ORDER BY date_local",
            ((today - timedelta(days=days - 1)).isoformat(), today.isoformat())).fetchall()
    except sqlite3.OperationalError:
        return None
    items = [{"date": r[0], "status": r[1], "flags": r[2], "persistent": bool(r[3]), "marked": bool(r[4]),
              "reasons": json.loads(r[5]), "metrics": json.loads(r[6]), "missing": json.loads(r[7]),
              "computed_at": r[8]} for r in rows]
    return {"algorithm": ALERT_ALGORITHM, "evidence_level": EVIDENCE, "today": today.isoformat(), "days": days,
            "active": active_alert(items, today), "items": items,
            "note": "Descriptive deviations from your own baseline; not a diagnosis."}


def active_alert(items: list[dict], today: date) -> dict[str, Any] | None:
    """The newest alert dated today or yesterday, unless today was assessed as ok. The one reading the
    coach, the brief and the notifier share."""
    by_date = {i["date"]: i for i in items}
    current = by_date.get(today.isoformat())
    if current and current["status"] == "ok":
        return None
    for item in (current, by_date.get((today - timedelta(days=1)).isoformat())):
        if item and item["status"] in LEVEL_LABEL:
            return {"date": item["date"], "level": item["status"], "reasons": item["reasons"]}
    return None


def episode_start(day: date, alert_days: set[date]) -> date:
    start = day
    while True:
        earlier = [start - timedelta(days=i) for i in range(1, EPISODE_GAP_DAYS + 2)]
        found = next((d for d in earlier if d in alert_days), None)
        if found is None:
            return start
        start = found


def pending_notification(connection: sqlite3.Connection, today: date) -> dict[str, Any] | None:
    """The message to send now, or None. Does not mark anything."""
    got = read_alerts(connection, today, 90)
    if not got or not got["active"]:
        return None
    active = got["active"]
    alert_days = {date.fromisoformat(i["date"]) for i in got["items"] if i["status"] in LEVEL_LABEL}
    start = episode_start(date.fromisoformat(active["date"]), alert_days).isoformat()
    sent = connection.execute(
        "SELECT 1 FROM alert_notifications WHERE episode_start=? OR last_alert_date>=?",
        (start, (date.fromisoformat(active["date"]) - timedelta(days=EPISODE_GAP_DAYS + 1)).isoformat())).fetchone()
    if sent:
        # same episode (also when the computed start moved): remember how far it reaches, send nothing
        return None
    text = "\n".join([f"身体指标提醒（{LEVEL_LABEL[active['level']]}，{active['date']}）",
                      *[f"- {r}" for r in active["reasons"]],
                      "建议降低训练强度，注意休息。这是和你自己平时的对比，不是诊断。"])
    return {"episode_start": start, "date": active["date"], "level": active["level"], "text": text}


def extend_episode(connection: sqlite3.Connection, today: date) -> None:
    """Move a notified episode's end forward while it keeps alerting, so it is not sent again."""
    got = read_alerts(connection, today, 90)
    if not got or not got["active"]:
        return
    day = date.fromisoformat(got["active"]["date"])
    with connection:
        connection.execute("UPDATE alert_notifications SET last_alert_date=? WHERE last_alert_date>=? AND last_alert_date<?",
                           (day.isoformat(), (day - timedelta(days=EPISODE_GAP_DAYS + 1)).isoformat(), day.isoformat()))


def mark_notified(connection: sqlite3.Connection, message: dict[str, Any]) -> None:
    with connection:
        connection.execute("INSERT OR IGNORE INTO alert_notifications VALUES (?,?,?,?)",
                           (message["episode_start"], message["date"], message["level"],
                            datetime.now(timezone.utc).isoformat()))

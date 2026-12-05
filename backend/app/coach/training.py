"""Read-only aggregate inputs and deterministic advice.

2026-11-25 (replaces HOLD_P3_ESCALATION on this branch): an unrecorded illness, injury, deload or race week is
treated as "none"; data is insufficient only without any recent HRV / resting HR or without recent load; with no
brake the day is "planned" and hubanalytics.training_plan spreads the mode's weekly load target over it. A
warning-level body alert is a brake. Recorded illness / injury still means rest."""
from __future__ import annotations

import json
import math
import sqlite3
from datetime import date, datetime, timedelta, timezone
from statistics import mean, stdev
from typing import Any, Literal, Mapping
from zoneinfo import ZoneInfo

from ..hubanalytics.alerts import read_alerts
from ..hubanalytics.l2 import ftp_on
from ..hubanalytics.scores import SCORES_V2_TABLE

TRAINING_ADVICE_VERSION = "training-advice-v1"
TRAINING_CONTRACT_VERSION = "coach-training-advice-v1"
EVIDENCE = "custom_unvalidated"
MODES = ("conservative", "standard", "aggressive")
TARGET_CTL_GROWTH = {"conservative": (2, 3), "standard": (3, 5), "aggressive": (5, 7)}
HKT = ZoneInfo("Asia/Hong_Kong")
DAY = timedelta(days=1)
LABELS = {
    "hrv_7d_below_baseline_minus_swc_2d": "HRV 七日均值连续两天低于个人阈值",
    "resting_hr_5bpm_above_baseline_2d": "静息心率连续两天高于基线至少 5 bpm",
    "sleep_below_6h_2nights": "连续两晚睡眠不足 6 小时",
    "checkin_at_or_below_2_2d": "连续两天打卡不高于 2",
    "illness": "已记录生病", "injury": "已记录受伤",
    "deload_week": "已记录减量周", "race_week": "已记录赛前安排",
    "body_alert_warning": "身体异常预警为警示级别",
    "missing_recovery": "近 3 天没有 HRV 和静息心率",
    "missing_load": "近期训练负荷数据不足",
    "high_tsb": "TSB 连续至少五天高于 +10，不等于应当加量",
    "weekly_target": "按进取档周目标安排",
}


def _number(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        return None
    return float(value)


def _json_object(value: Any) -> dict:
    try:
        result = json.loads(value)
    except (TypeError, ValueError):
        return {}
    return result if isinstance(result, dict) else {}


def _rows(connection: sqlite3.Connection, sql: str, args: tuple = ()) -> list:
    try:
        return connection.execute(sql, args).fetchall()
    except sqlite3.OperationalError as exc:
        # Older/empty stores may lack derived tables; don't hide a broken query or outage.
        if str(exc).startswith("no such table:"):
            return []
        raise


def training_settings(connection: sqlite3.Connection, *, now: datetime | None = None) -> dict[str, Any]:
    instant = (now or datetime.now(timezone.utc)).isoformat()
    rows = _rows(connection, "SELECT value_json FROM athlete_settings_history WHERE setting_name='training_aggressiveness'"
                 " AND effective_from<=? AND (effective_to IS NULL OR effective_to>?)"
                 " ORDER BY effective_from DESC, id DESC LIMIT 1", (instant, instant))
    try:
        mode = json.loads(rows[0][0]) if rows else None
    except (TypeError, ValueError):
        mode = None
    return {"training_aggressiveness": mode if mode in MODES else "aggressive", "auto_increase": False,
            "evidence_level": EVIDENCE, "unvalidated": True}


def _day_map(rows) -> dict:
    result, duplicates = {}, set()
    for row in rows:
        try:
            day = date.fromisoformat(row.get("date", ""))
        except (TypeError, ValueError):
            continue
        if day in result:
            duplicates.add(day)
        elif row["date"] == day.isoformat():
            result[day] = row
    return {d: r for d, r in result.items() if d not in duplicates}


def _relative(row, *, swc=False) -> float | None:
    value, baseline = (_number(row.get(key)) for key in ("value", "baseline"))
    margin = _number(row.get("swc")) if swc else 0.0
    if value is None or baseline is None or min(value, baseline) <= 0 or margin is None or margin < 0:
        return None
    return value - (baseline - margin)


def _bounded(row, lower: float, upper: float) -> float | None:
    value = _number(row.get("value"))
    return value if value is not None and lower <= value <= upper else None


def evaluate_training_rules(data: Mapping[str, Any], *, today: date, mode: str = "aggressive",
                            auto_increase: bool = False) -> dict[str, Any]:
    """Use calendar dates, never row adjacency. The legacy enable argument has no effect."""
    if mode not in MODES:
        raise ValueError(f"mode must be one of {MODES}")
    reasons, missing = [], []
    for field, read, threshold, code in (
        ("hrv", lambda r: _relative(r, swc=True), lambda x: x < 0, "hrv_7d_below_baseline_minus_swc_2d"),
        ("resting_hr", _relative, lambda x: x >= 5, "resting_hr_5bpm_above_baseline_2d"),
        ("sleep", lambda r: _bounded(r, .01, 24), lambda x: x < 6, "sleep_below_6h_2nights"),
        ("checkins", lambda r: _bounded(r, 1, 5), lambda x: x <= 2, "checkin_at_or_below_2_2d"),
    ):
        by_date = _day_map(data.get(field, ()))
        current, previous, older = (read(by_date.get(today - i * DAY, {})) for i in range(3))
        if current is None or previous is None:
            missing.append(field)
        # No current observation cannot clear a brake from the previous two days.
        pair = (previous, older) if current is None else (current, previous)
        if all(value is not None and threshold(value) for value in pair):
            reasons.append(code)

    protections = {key: data.get(key) is True for key in ("illness", "injury", "deload_week", "race_week")}
    flags = [key for key in ("illness", "injury") if protections[key] is True or key in data.get("flags", ())]
    reasons.extend(flags)
    if data.get("alert_warning") is True:
        reasons.append("body_alert_warning")
    brakes = reasons.copy()
    exemptions = [key for key in ("deload_week", "race_week") if protections[key] is True]
    reasons.extend(exemptions)
    load = _day_map(data.get("tsb", ()))
    tsb = [_number(load.get(today - i * DAY, {}).get("value")) for i in range(5)]
    high_tsb = all(value is not None and value > 10 for value in tsb)
    recent = [today - i * DAY for i in range(3)]
    no_recovery = not any(_number(_day_map(data.get(field, ())).get(d, {}).get("value")) is not None
                          for field in ("hrv", "resting_hr") for d in recent)
    missing_load = all(_number(load.get(d, {}).get("value")) is None for d in recent)
    undertrained = high_tsb and not brakes and not exemptions and not no_recovery
    if no_recovery:
        reasons.append("missing_recovery")
    if missing_load:
        reasons.append("missing_load")
    if high_tsb and not exemptions:
        reasons.append("high_tsb")

    zone = duration = None
    if brakes:
        status, decision = "brake", "rest"
        plan = "建议休息，不加量。"
        ftp, hr_max = _number(data.get("ftp_w")), _number(data.get("hr_max"))
        power_zone = f"低于 FTP 的 55%（<{ftp * .55:g} W）" if ftp is not None and ftp > 0 else None
        heart_zone = f"低于最大心率的 60%（<{hr_max * .6:g} bpm）" if hr_max is not None and 0 < hr_max <= 230 else None
        if not flags and protections["illness"] is False and protections["injury"] is False:
            # same decision as the training plan: only recorded illness / injury means rest-only
            zone = power_zone or heart_zone
            decision, duration = "recovery", 30
            plan = f"可休息，或恢复骑行 {duration} 分钟，{zone or '轻松强度'}；不加量。"
    elif exemptions:
        status, decision = "protected_week", "hold"
        plan = "保留现有减量或赛前安排，不增加训练负荷。"
    elif no_recovery or missing_load:
        status, decision = "insufficient_data", "hold"
        plan = "缺少近期恢复或负荷数据，暂不制定新训练安排。"
    else:
        status, decision = "planned", "train"
        plan = "按进取档周目标训练，具体见课表。"
        reasons.append("weekly_target")
    ctl_min, ctl_max = TARGET_CTL_GROWTH[mode]
    return {
        "advice_version": TRAINING_ADVICE_VERSION, "evidence_level": EVIDENCE, "unvalidated": True,
        "date": today.isoformat(), "mode": mode, "auto_increase": status == "planned", "status": status, "decision": decision,
        "brake": bool(brakes), "brake_reasons": brakes, "reason_codes": reasons, "reasons": [LABELS[r] for r in reasons],
        "high_tsb_streak": high_tsb, "undertraining_signal": undertrained, "missing_recovery": missing,
        "target_zone": zone, "duration_min": duration, "weekly_target": None, "completed": _number(data.get("weekly_ctl_change")),
        "unit": "ΔCTL", "target_ctl_growth": {"min": ctl_min, "max": ctl_max},
        "build_tsb_target": {"min": -25, "max": -10}, "cycle": "3 build weeks + 1 deload week",
        "plan": f"{today.isoformat()}：{plan}",
    }


def _weeks(load: dict, today: date) -> tuple[list[dict], float | None]:
    monday = today - today.weekday() * DAY
    empty = (None, None, None)

    def summary(start: date, end: date) -> dict:
        days = (end - start).days + 1
        trimp = [v for i in range(days) if (v := _number(load.get(start + i * DAY, empty)[0])) is not None]
        covered = len(trimp)
        first, last = (_number(load.get(d, empty)[1]) for d in (start - DAY, end))
        complete = days > 0 and covered == days
        return {"start": start.isoformat(), "end": end.isoformat(), "days_with_load": covered,
                "trimp": round(sum(trimp), 1) if complete else None,
                "ctl_change": round(last - first, 2) if complete and first is not None and last is not None else None}

    completed = [summary(monday - i * 7 * DAY, monday - (i - 1) * 7 * DAY - DAY) for i in range(4, 0, -1)]
    return completed, summary(monday, today - DAY)["ctl_change"]


def _alert_warning(connection: sqlite3.Connection, today: date) -> bool:
    got = read_alerts(connection, today, 2)
    return bool(got and got["active"] and got["active"]["level"] == "warning")


def candidate_context(connection: sqlite3.Connection, today: date) -> dict[str, Any]:
    """Use bounded daily aggregates; identifiers, notes and provenance strings stay local."""
    as_of, start = today.isoformat(), (today - 6 * DAY).isoformat()
    rows = _rows(connection, "SELECT date_local, resting_hr, hrv_sdnn_ms, sleep_s, sources_json"
                 " FROM derived_daily_health WHERE date_local BETWEEN ? AND ?", ((today - 40 * DAY).isoformat(), as_of))
    health: dict[date, tuple[float | None, float | None, float | None, dict]] = {
        date.fromisoformat(d): (_number(r), _number(h), _number(s), _json_object(src)) for d, r, h, s, src in rows}

    def observation(day: date, idx: Literal[0, 1], field: str) -> tuple[float | None, str | None]:
        record = health.get(day)
        if record:
            value, source = record[idx], record[3].get(field)
            if value is not None and value > 0 and isinstance(source, str) and source.startswith("healthkit:com.apple.health"):
                return value, source
        return None, None

    def same_source(day: date, offsets: range, idx: Literal[0, 1], field: str, source: str | None) -> list[float]:
        if source is None:
            return []
        return [value for i in offsets for value, origin in (observation(day - i * DAY, idx, field),)
                if value is not None and origin == source]

    hrv, rhr, sleep = [], [], []
    for i in range(6, -1, -1):
        day = today - i * DAY
        src = next((s for j in range(7) if (s := observation(day - j * DAY, 1, "hrv_sdnn_ms")[1])), None)
        recent = same_source(day, range(7), 1, "hrv_sdnn_ms", src)
        baseline = same_source(day, range(7, 35), 1, "hrv_sdnn_ms", src)
        hrv.append({"date": day.isoformat(), "value": mean(recent) if len(recent) >= 4 else None,
                    "baseline": mean(baseline) if len(baseline) >= 14 else None,
                    "swc": .5 * stdev(baseline) if len(baseline) >= 14 else None,
                    "recent_n": len(recent), "baseline_n": len(baseline)})
        value, src = observation(day, 0, "resting_hr")
        baseline = same_source(day, range(1, 29), 0, "resting_hr", src)
        rhr.append({"date": day.isoformat(), "value": value, "baseline": mean(baseline) if len(baseline) >= 14 else None,
                    "baseline_n": len(baseline)})
        seconds = health[day][2] if day in health else None
        sleep.append({"date": day.isoformat(), "value": seconds / 3600 if seconds is not None else None})

    checks = _rows(connection, "SELECT date_local, feel FROM subjective_checkin WHERE date_local BETWEEN ? AND ? ORDER BY date_local", (start, as_of))
    load = {date.fromisoformat(d): (trimp, ctl, tsb) for d, trimp, ctl, tsb in _rows(connection,
            "SELECT date_local, trimp, ctl, tsb FROM derived_daily_load WHERE date_local BETWEEN ? AND ?",
            ((today - 35 * DAY).isoformat(), as_of))}
    weekly, current = _weeks(load, today)
    scores = _rows(connection, f"SELECT date_local, score, value, coverage, algorithm_version FROM {SCORES_V2_TABLE}"
                  " WHERE date_local BETWEEN ? AND ? AND score IN ('recovery','sleep','load') ORDER BY date_local, score", (start, as_of))
    active = {r[0] for r in _rows(connection, "SELECT DISTINCT kind FROM knowledge_annotations"
              " WHERE status='active' AND kind IN ('illness','injury') AND date_start<=? AND date_end>=?", (as_of, as_of))}
    week_end = today + (7 - today.weekday()) * DAY
    # Recognize explicit, dated evidence; no entry does not mean a confirmed negative.
    race = _rows(connection, "SELECT 1 FROM knowledge_annotations WHERE status='active' AND kind='race'"
                 " AND date_start<? AND date_end>=? LIMIT 1", (week_end.isoformat(), as_of))

    def midnight_utc(day: date) -> str:
        return datetime.combine(day, datetime.min.time(), HKT).astimezone(timezone.utc).isoformat()

    events = {r[0] for r in _rows(connection, "SELECT DISTINCT event_type FROM calendar_events"
              " WHERE event_type IN ('deload','race') AND julianday(start_time_utc)<julianday(?)"
              " AND julianday(COALESCE(end_time_utc,start_time_utc))>=julianday(?)", (midnight_utc(week_end), midnight_utc(today)))}
    params = _rows(connection, "SELECT params_json FROM derived_runs WHERE job='l2' AND julianday(computed_at)<julianday(?)"
                   " ORDER BY id DESC LIMIT 1", (midnight_utc(today + DAY),))
    ftp = _number(ftp_on(connection, as_of))
    return {
        "units": {"hrv": "ms (7-day SDNN mean)", "resting_hr": "bpm", "sleep": "hours", "tsb": "CTL - ATL"},
        "hrv": hrv, "resting_hr": rhr, "sleep": sleep,
        "checkins": [{"date": d, "value": f} for d, f in checks],
        "tsb": [{"date": d.isoformat(), "value": _number(load[d][2])} for d in sorted(load) if d.isoformat() >= start],
        "scores_v2": [{"date": d, "score": score, "value": _number(value), "coverage": _number(coverage),
                       "algorithm_version": version, "evidence_level": EVIDENCE} for d, score, value, coverage, version in scores],
        "weekly_load": weekly, "weekly_ctl_change": current, "ftp_w": ftp,
        "hr_max": _number(_json_object(_json_object(params[0][0]).get("session")).get("hr_max")) if params else None,
        "alert_warning": _alert_warning(connection, today),
        "illness": True if "illness" in active else None, "injury": True if "injury" in active else None,
        "race_week": True if race or "race" in events else None, "deload_week": True if "deload" in events else None,
    }


def training_snapshot(connection: sqlite3.Connection, today: date) -> tuple[dict, dict, dict]:
    settings = training_settings(connection)
    inputs = candidate_context(connection, today)
    return settings, inputs, evaluate_training_rules(inputs, today=today, mode=settings["training_aggressiveness"])


def advice_line(advice: Mapping[str, Any]) -> str:
    return f"训练建议（候选规则，未验证 · {advice['mode']}）：{advice['plan']} 依据：{'；'.join(advice['reasons'])}。"

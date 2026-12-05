"""Suggested bedtime for tonight (custom_unvalidated).

  need      scores.sleep_need_h for tomorrow (personal 28-day median clamped to 7-9 h)
  extra     +EXTRA_PER_TRIGGER minutes (at most EXTRA_MAX) for each of: a heavy training day today (today's load at or
            above the HEAVY_PERCENTILE of the training days of the last 28), and a tense day today (HIGH_MIN minutes
            of high body tension, or RAISED_MIN minutes of moderate-or-high)
  debt      sum over the last 7 nights of (need - slept), floored at 0; needs >= MIN_NIGHTS nights
  wake      median sleep_offset_min of the last 28 days (minutes from local midnight), >= MIN_WAKE nights
  catch-up  a third of the debt, at most MAX_CATCHUP_MIN; extra and catch-up together at most ADDED_MAX
  target    need + extra + catch-up
  bedtime   wake - target - LATENCY_MIN
  reason    one sentence naming what moved the figure (also last night's short or broken sleep, low evening energy)
  tip       when body tension since EVENING_HOUR averages EVENING_TENSE or more
  push      when debt >= PUSH_DEBT_MIN or tomorrow is a heavy day; extra minutes for today alone only change the web advice
  limits    at most WEEKLY_CAP reminders per Monday-Sunday week; after two nights in a row on time (asleep
            within ON_TIME_GRACE_MIN of that night's suggested bedtime) one night is skipped
"Heavy tomorrow": the coach's deterministic rules (coach.training.training_snapshot) decide first; a rest or
recovery decision means not heavy. Otherwise a hard session in the training plan, or a calendar event
(HARD_EVENTS), marks it.
Settings: athlete_settings_history 'bedtime_reminder' = {"enabled": bool, "time": "HH:MM"} (HKT).
"""
from __future__ import annotations

import json
import re
import sqlite3
from datetime import date, datetime, timedelta, timezone
from statistics import median
from typing import Any, Callable
from zoneinfo import ZoneInfo

from ..coach.training import training_snapshot
from .core import percentile
from .energy import ALGORITHM_VERSION as ENERGY_VERSION
from .tension import display_name
from .scores import sleep_need_h

BEDTIME_ALGORITHM = "bedtime-v2"
EVIDENCE = "custom_unvalidated"
HKT = ZoneInfo("Asia/Hong_Kong")
MIN_NIGHTS, MIN_WAKE = 4, 7
MAX_CATCHUP_MIN = 45
LATENCY_MIN = 15
PUSH_DEBT_MIN = 30
WEEKLY_CAP = 3
ON_TIME_GRACE_MIN = 30
EASY_DECISIONS = ("rest", "recovery")
PAUSE_DDL = "CREATE TABLE IF NOT EXISTS bedtime_pauses(date_local TEXT PRIMARY KEY)"
HARD_EVENTS = ("race", "hard", "interval", "long")
DEFAULTS = {"enabled": True, "time": "21:00"}
EXTRA_PER_TRIGGER, EXTRA_MAX, ADDED_MAX = 30, 60, 75
HEAVY_PERCENTILE, HEAVY_MIN_DAYS = 0.75, 5
HIGH_MIN, RAISED_MIN = 60, 180
EVENING_HOUR, EVENING_TENSE = 18, 51.0
SHORT_NIGHT_H, LOW_EFFICIENCY, LOW_ENERGY = 1.0, 0.80, 30.0
TIP = "今晚压力偏高：睡前留 15 分钟放松（调暗灯光、慢呼吸），别再喝咖啡。"
TIME_RE = re.compile(r"([01]\d|2[0-3]):[0-5]\d")
SENT_DDL = "CREATE TABLE IF NOT EXISTS bedtime_notifications(date_local TEXT PRIMARY KEY, notified_at TEXT NOT NULL)"


def _query(connection, sql, args=()) -> list:
    try:
        return connection.execute(sql, args).fetchall()
    except sqlite3.OperationalError as exc:
        if str(exc).startswith("no such table:"):
            return []
        raise


def settings(connection: sqlite3.Connection) -> dict[str, Any]:
    rows = _query(connection, "SELECT value_json FROM athlete_settings_history WHERE setting_name='bedtime_reminder'"
                  " ORDER BY effective_from DESC, id DESC LIMIT 1")
    try:
        stored = json.loads(rows[0][0]) if rows else {}
        enabled, at = stored.get("enabled"), stored.get("time")
    except (ValueError, TypeError, AttributeError):
        enabled = at = None
    return {"enabled": enabled if isinstance(enabled, bool) else DEFAULTS["enabled"],
            "time": at if isinstance(at, str) and TIME_RE.fullmatch(at) else DEFAULTS["time"]}


def save_settings(connection: sqlite3.Connection, enabled: bool, at: str) -> dict[str, Any]:
    if not TIME_RE.fullmatch(at):
        raise ValueError("time must be HH:MM")
    with connection:
        connection.execute(
            "INSERT INTO athlete_settings_history(setting_name,value_json,effective_from,source_system,source_record_id)"
            " VALUES ('bedtime_reminder',?,?,'phh_user','bedtime-settings')",
            (json.dumps({"enabled": enabled, "time": at}), datetime.now(timezone.utc).isoformat()))
    return settings(connection)


def _clock(minutes: float) -> str:
    total = int(5 * round(minutes / 5)) % 1440
    return f"{total // 60:02d}:{total % 60:02d}"


def coach_advice(connection: sqlite3.Connection, today: date, snapshot: Callable) -> dict[str, Any] | None:
    try:
        advice = snapshot(connection, today)[2]
    except sqlite3.OperationalError:
        return None
    return {"status": advice["status"], "decision": advice["decision"]}


def day_inputs(connection: sqlite3.Connection, today: date) -> dict[str, Any]:
    """Today's training load, body tension and evening energy; each is None when not recorded."""
    out: dict[str, Any] = {"load_today": None, "heavy_load": None, "tension_minutes": None, "evening_tension": None,
                           "evening_energy": None, "last_efficiency": None}
    loads = dict(tuple(r) for r in _query(
        connection, "SELECT date_local, trimp FROM derived_daily_load WHERE date_local BETWEEN ? AND ?",
        ((today - timedelta(days=28)).isoformat(), today.isoformat())))
    out["load_today"] = loads.get(today.isoformat())
    training = [v for d, v in loads.items() if d != today.isoformat() and v and v > 0]
    if out["load_today"] is not None and len(training) >= HEAVY_MIN_DAYS:
        out["heavy_load"] = out["load_today"] >= percentile(training, HEAVY_PERCENTILE)
    rows = _query(connection, "SELECT payload_json FROM derived_daily_energy WHERE date_local=? AND algorithm_version=?",
                  (today.isoformat(), ENERGY_VERSION))
    if rows:
        payload = json.loads(rows[0][0])
        tense = payload.get("tension") or {}
        if tense.get("status") == "ok":
            out["tension_minutes"] = tense["band_minutes"]
            evening = [s["score"] for s in tense["series"] if s["state"] == "quiet"
                       and datetime.fromisoformat(s["time"]).astimezone(HKT).hour >= EVENING_HOUR]
            if evening:
                out["evening_tension"] = round(sum(evening) / len(evening), 1)
        as_of = payload.get("as_of")
        if as_of and datetime.fromisoformat(as_of).astimezone(HKT).hour >= EVENING_HOUR - 1:
            out["evening_energy"] = payload.get("current_value")
    try:
        row = connection.execute("SELECT sleep_efficiency FROM derived_daily_health WHERE date_local=?", (today.isoformat(),)).fetchone()
        out["last_efficiency"] = row[0] if row else None
    except sqlite3.OperationalError:
        pass
    return out


def tense_day(minutes: dict | None) -> bool:
    return bool(minutes) and (minutes.get("high", 0) >= HIGH_MIN
                              or minutes.get("high", 0) + minutes.get("moderate", 0) >= RAISED_MIN)


def reason_sentence(parts: list[str], added: int) -> str:
    if not parts:
        return "按你平时的睡眠需求安排。"
    return "、".join(parts) + (f"，今晚多留 {added} 分钟睡眠。" if added else "，按平时的时间安排即可。")


def suggest(connection: sqlite3.Connection, today: date, snapshot: Callable = training_snapshot) -> dict[str, Any]:
    tomorrow = today + timedelta(days=1)
    rows = {date.fromisoformat(d): {"sleep_s": s, "sleep_offset_min": o} for d, s, o in _query(
        connection, "SELECT date_local, sleep_s, sleep_offset_min FROM derived_daily_health WHERE date_local BETWEEN ? AND ?",
        ((today - timedelta(days=35)).isoformat(), today.isoformat()))}
    need = sleep_need_h(tomorrow, rows)
    nights = [rows[d]["sleep_s"] / 3600 for i in range(7)
              if (d := today - timedelta(days=i)) in rows and rows[d]["sleep_s"]]
    wakes = [rows[d]["sleep_offset_min"] for i in range(28)
             if (d := today - timedelta(days=i)) in rows and rows[d]["sleep_offset_min"] is not None]
    debt = None if need is None or len(nights) < MIN_NIGHTS else max(0.0, sum(need - h for h in nights)) * 60
    midnight = datetime.combine(tomorrow, datetime.min.time(), HKT)

    def utc(moment: datetime) -> str:
        return moment.astimezone(timezone.utc).isoformat()

    marks = ",".join("?" * len(HARD_EVENTS))
    advice = coach_advice(connection, today, snapshot)
    scheduled = bool(_query(connection, f"SELECT 1 FROM calendar_events WHERE event_type IN ({marks})"
                        " AND julianday(start_time_utc)>=julianday(?) AND julianday(start_time_utc)<julianday(?) LIMIT 1",
                        (*HARD_EVENTS, utc(midnight), utc(midnight + timedelta(days=1)))))
    planned_hard = bool(_query(connection, "SELECT 1 FROM training_plan_drafts WHERE date_local=? AND status!='withdrawn'"
                               " AND json_extract(content_json,'$.kind')='hard'", (tomorrow.isoformat(),)))
    heavy = (scheduled or planned_hard) and not (advice and advice["decision"] in EASY_DECISIONS)
    out: dict[str, Any] = {
        "algorithm": BEDTIME_ALGORITHM, "evidence_level": EVIDENCE, "date": today.isoformat(),
        "need_h": None if need is None else round(need, 2), "debt_min": None if debt is None else round(debt),
        "nights_used": len(nights), "usual_wake": _clock(median(wakes)) if len(wakes) >= MIN_WAKE else None,
        "heavy_tomorrow": heavy, "coach": advice, "bedtime": None, "catch_up_min": None, "extra_min": None, "target_sleep_h": None, "why": None, "tip": None,
        "reason": None, "should_push": False}
    if need is None or len(wakes) < MIN_WAKE:
        out["reason"] = "insufficient_sleep_history"
        return out
    inputs = day_inputs(connection, today)
    tense = tense_day(inputs["tension_minutes"])
    extra = min(EXTRA_MAX, EXTRA_PER_TRIGGER * (bool(inputs["heavy_load"]) + tense))
    catch_up = 0 if debt is None else min(MAX_CATCHUP_MIN, debt / 3, max(0, ADDED_MAX - extra))
    owes = debt is not None and debt >= PUSH_DEBT_MIN
    last = rows.get(today, {}).get("sleep_s")
    parts = [text for on, text in (
        (bool(inputs["heavy_load"]), "今天训练量大"), (tense, f"今天{display_name()}偏高的时间长"),
        (owes, "" if debt is None else f"近 7 晚少睡约 {debt / 60:.1f} 小时"),
        (bool(last) and last / 3600 < need - SHORT_NIGHT_H, "昨晚睡得偏短"),
        (inputs["last_efficiency"] is not None and inputs["last_efficiency"] < LOW_EFFICIENCY, "昨晚睡得不踏实"),
        (inputs["evening_energy"] is not None and inputs["evening_energy"] <= LOW_ENERGY, "傍晚电量偏低"),
        (heavy, "明天有强度课")) if on]
    out.update(catch_up_min=round(catch_up), extra_min=extra, target_sleep_h=round(need + (extra + catch_up) / 60, 2),
               bedtime=_clock(median(wakes) - need * 60 - extra - catch_up - LATENCY_MIN),
               why=reason_sentence(parts, round(extra + catch_up)),
               tip=TIP if inputs["evening_tension"] is not None and inputs["evening_tension"] >= EVENING_TENSE else None,
               inputs=inputs, should_push=heavy or owes)
    return out


def message(s: dict[str, Any]) -> str:
    text = (f"睡觉提醒：建议 {s['bedtime']} 前上床，目标睡 {s['target_sleep_h']:.1f} 小时（常见起床 {s['usual_wake']}）。"
            f"{s['why']}")
    return text + ("\n" + s["tip"] if s.get("tip") else "")


def on_time(connection: sqlite3.Connection, wake_day: date) -> bool:
    """Whether the night ending on wake_day started in time. sleep_onset_min counts from that day's local
    midnight (negative = the evening before)."""
    rows = _query(connection, "SELECT sleep_onset_min FROM derived_daily_health WHERE date_local=?", (wake_day.isoformat(),))
    if not rows or rows[0][0] is None:
        return False
    bedtime = suggest(connection, wake_day - timedelta(days=1))["bedtime"]
    if bedtime is None:
        return False
    hour, minute = map(int, bedtime.split(":"))
    target = hour * 60 + minute - (1440 if hour >= 12 else 0)
    return rows[0][0] <= target + ON_TIME_GRACE_MIN


def pending_push(connection: sqlite3.Connection, now: datetime, deliver: Callable[[str], Any] | None = None) -> str:
    """The message to send now (marking it sent), else ''. At most one per Hong Kong day. If deliver raises,
    nothing is marked."""
    local = now.astimezone(HKT)
    today = local.date()
    config = settings(connection)
    if not config["enabled"] or local.strftime("%H:%M") < config["time"]:
        return ""
    suggestion = suggest(connection, today)
    if not suggestion["should_push"]:
        return ""
    with connection:
        connection.execute(SENT_DDL)
        connection.execute(PAUSE_DDL)
    monday = today - timedelta(days=today.weekday())
    sent = connection.execute("SELECT count(*) FROM bedtime_notifications WHERE date_local BETWEEN ? AND ?",
                              (monday.isoformat(), today.isoformat())).fetchone()[0]
    if sent >= WEEKLY_CAP:
        return ""
    paused = {r[0] for r in connection.execute("SELECT date_local FROM bedtime_pauses WHERE date_local IN (?,?)",
                                              ((today - timedelta(days=1)).isoformat(), today.isoformat()))}
    if today.isoformat() in paused:
        return ""
    if not paused and on_time(connection, today) and on_time(connection, today - timedelta(days=1)):
        with connection:
            connection.execute("INSERT INTO bedtime_pauses VALUES (?)", (today.isoformat(),))
        return ""
    with connection:
        changed = connection.execute("INSERT OR IGNORE INTO bedtime_notifications VALUES (?,?)",
                                     (today.isoformat(), now.astimezone(timezone.utc).isoformat())).rowcount
        if changed and deliver:
            deliver(message(suggestion))          # inside the transaction: a failed write rolls the mark back
    return message(suggestion) if changed else ""

"""Weekly review, Monday..Sunday (Hong Kong). Deterministic: no model, no advice logic of its own.

Next week's focus is the output of the coach's rule function (coach.training.training_snapshot) on the
day after the week ends; the weekly target is that function's CTL growth range. Each section degrades to
null when its data is missing.
"""
from __future__ import annotations

import json
import sqlite3
from datetime import date, datetime, timedelta, timezone
from statistics import fmean
from typing import Any, Callable

from ..coach.training import training_snapshot
from .alerts import LEVEL_LABEL, read_alerts
from .bedtime import tense_day
from .energy import ALGORITHM_VERSION as ENERGY_VERSION
from .tension import display_name
from .fueling import FIXED_NOTICE, fueling_summary
from .power_curve import all_bests, curve
from .scores import read_score_rows, sleep_need_h
from .weekly_load import build_consistency, p3_week_targets

REVIEW_ALGORITHM = "weekly-review-v1"
EVIDENCE = "custom_unvalidated"
DDL = ("CREATE TABLE IF NOT EXISTS weekly_reviews(week_start TEXT PRIMARY KEY, content_json TEXT NOT NULL,"
       " text TEXT NOT NULL, algorithm_version TEXT NOT NULL, computed_at TEXT NOT NULL, notified_at TEXT)")
WINDOW_NAMES = {"5": "5 秒", "60": "1 分钟", "300": "5 分钟", "480": "8 分钟", "720": "12 分钟",
                "1200": "20 分钟", "3600": "60 分钟"}


def last_full_week(today: date) -> date:
    """Monday of the newest week that has ended before `today`."""
    return today - timedelta(days=today.weekday() + 7)


def _query(connection, sql, args=()) -> list:
    try:
        return connection.execute(sql, args).fetchall()
    except sqlite3.OperationalError as exc:
        if str(exc).startswith("no such table:"):
            return []
        raise


def _mean(values) -> float | None:
    present = [v for v in values if v is not None]
    return round(fmean(present), 1) if present else None


def _load(connection, start: date, end: date, mode_target: dict) -> dict:
    rows = {r[0]: r for r in _query(
        connection, "SELECT date_local, sessions, trimp, ctl, tsb FROM derived_daily_load WHERE date_local BETWEEN ? AND ?",
        ((start - timedelta(days=1)).isoformat(), end.isoformat()))}
    week = [rows[d] for i in range(7) if (d := (start + timedelta(days=i)).isoformat()) in rows]
    before, last = rows.get((start - timedelta(days=1)).isoformat()), rows.get(end.isoformat())
    complete = len(week) == 7
    change = round(last[3] - before[3], 1) if complete and before and last else None
    status = None if change is None else ("below" if change < mode_target["min"] else
                                          "above" if change > mode_target["max"] else "within")
    return {"days_with_data": len(week), "sessions": sum(r[1] for r in week) if week else None,
            "trimp": round(sum(r[2] for r in week), 1) if week else None,
            "ctl_start": None if not before else round(before[3], 1), "ctl_end": None if not last else round(last[3], 1),
            "ctl_change": change, "target_ctl_growth": mode_target, "vs_target": status,
            "tsb_end": None if not last else round(last[4], 1)}


def _sleep(connection, start: date) -> dict:
    rows = {date.fromisoformat(d): {"sleep_s": s} for d, s in _query(
        connection, "SELECT date_local, sleep_s FROM derived_daily_health WHERE date_local BETWEEN ? AND ?",
        ((start - timedelta(days=28)).isoformat(), (start + timedelta(days=6)).isoformat()))}
    nights, met, judged = [], 0, 0
    for i in range(7):
        day = start + timedelta(days=i)
        seconds = rows.get(day, {}).get("sleep_s")
        if not seconds:
            continue
        nights.append(seconds / 3600)
        need = sleep_need_h(day, rows)
        if need is not None:
            judged += 1
            met += seconds / 3600 >= need
    return {"nights": len(nights), "mean_h": _mean(nights), "nights_meeting_need": met if judged else None,
            "nights_judged": judged}


def _recovery(connection, start: date, end: date) -> dict:
    try:
        rows = read_score_rows(connection, start.isoformat(), end.isoformat())
    except sqlite3.OperationalError:
        rows = []
    series = [{"date": r[0], "value": r[2]} for r in rows if r[1] == "recovery" and r[2] is not None]
    values = [s["value"] for s in series]
    trend = None
    if len(values) >= 4:
        half = len(values) // 2
        delta = fmean(values[-half:]) - fmean(values[:half])
        trend = "up" if delta >= 5 else "down" if delta <= -5 else "flat"
    return {"series": series, "mean": _mean(values), "trend": trend}


def _records(connection, start: date, end: date) -> list[dict] | None:
    rows = all_bests(connection)
    if rows is None:
        return None
    week = curve(rows, start, end)
    before = curve(rows, start - timedelta(days=365), start - timedelta(days=1))
    return [{"window_s": int(w), "watts": v["watts"], "previous_watts": before[w]["watts"], "date": v["date"]}
            for w, v in sorted(week.items(), key=lambda kv: int(kv[0]))
            if w in before and v["watts"] > before[w]["watts"]]


def _consistency(connection, end: date) -> dict | None:
    try:
        got = build_consistency(connection, end + timedelta(days=1), p3_week_targets(connection))
    except sqlite3.OperationalError:
        return None
    return {k: got[k] for k in ("streak", "met_rate", "assessed_weeks", "gap_weeks")}


def _tension(connection, start: date, end: date) -> dict | None:
    """Per-band minutes of the week's days that have a tension result."""
    rows = _query(connection, "SELECT date_local, payload_json FROM derived_daily_energy WHERE date_local BETWEEN ? AND ?"
                  " AND algorithm_version=?", (start.isoformat(), end.isoformat(), ENERGY_VERSION))
    days = [t["band_minutes"] for _, blob in (tuple(r) for r in rows)
            if (t := json.loads(blob).get("tension")) and t.get("status") == "ok"]
    if not days:
        return None
    return {"days": len(days), "mean_minutes": {k: round(fmean(d.get(k, 0) for d in days)) for k in ("relaxed", "light", "moderate", "high")},
            "tense_days": sum(tense_day(d) for d in days)}


def compose(connection: sqlite3.Connection, week_start: date, snapshot: Callable = training_snapshot) -> dict[str, Any]:
    if week_start.weekday() != 0:
        raise ValueError("week_start must be a Monday")
    end = week_start + timedelta(days=6)
    _, _, advice = snapshot(connection, end + timedelta(days=1))
    checks = _query(connection, "SELECT feel FROM subjective_checkin WHERE date_local BETWEEN ? AND ?",
                    (week_start.isoformat(), end.isoformat()))
    alerts = read_alerts(connection, end, 7)
    fuel = fueling_summary(connection, end, 7)
    rides = fuel["rides"]
    return {
        "algorithm": REVIEW_ALGORITHM, "evidence_level": EVIDENCE,
        "week_start": week_start.isoformat(), "week_end": end.isoformat(),
        "training": _load(connection, week_start, end, advice["target_ctl_growth"]),
        "sleep": _sleep(connection, week_start), "recovery": _recovery(connection, week_start, end),
        "checkins": {"n": len(checks), "mean": _mean([c[0] for c in checks])},
        "alerts": None if alerts is None else
        {"days": sum(i["status"] in LEVEL_LABEL for i in alerts["items"]), "assessed_days": len(alerts["items"])},
        "fueling": {"rides": fuel["rides_total"], "rides_with_cgm": fuel["rides_covered"],
                    "rides_with_low": sum(bool(r["low_minutes"] or r["post_low_minutes"]) for r in rides),
                    "long_rides": sum(r["carb_guidance"]["g_per_hour"][1] > 0 for r in rides),
                    "long_rides_without_intake_log": sum(r["carb_guidance"]["g_per_hour"][1] > 0
                                                         and not r["intake"]["recorded"] for r in rides),
                    "notice": FIXED_NOTICE},
        "power_records": _records(connection, week_start, end),
        "consistency": _consistency(connection, end),
        "tension": _tension(connection, week_start, end),
        "next_focus": {"date": advice["date"], "mode": advice["mode"], "status": advice["status"],
                       "plan": advice["plan"], "reasons": advice["reasons"]},
    }


def render(review: dict[str, Any]) -> str:
    def show(value, unit=""):
        return "无数据" if value is None else f"{value}{unit}"

    t, s, r, c = review["training"], review["sleep"], review["recovery"], review["checkins"]
    target = t["target_ctl_growth"]
    verdict = {"below": "低于目标", "within": "在目标内", "above": "高于目标", None: "无法判断"}[t["vs_target"]]
    lines = [f"每周回顾 {review['week_start']} ～ {review['week_end']}",
             f"训练：{show(t['sessions'], ' 次')}，负荷 {show(t['trimp'])}；CTL 变化 {show(t['ctl_change'])}"
             f"（目标 +{target['min']}～+{target['max']}，{verdict}），周末 TSB {show(t['tsb_end'])}",
             f"睡眠：平均 {show(s['mean_h'], ' 小时')}，达标 {show(s['nights_meeting_need'])}/{s['nights_judged']} 晚",
             f"恢复分：平均 {show(r['mean'])}，走势 " +
             {"up": "上升", "down": "下降", "flat": "持平", None: "数据不足"}[r["trend"]],
             f"打卡：{c['n']} 天，平均 {show(c['mean'])}"]
    alerts = review["alerts"]
    lines.append("异常提醒：" + ("未计算" if alerts is None else f"{alerts['days']} 天"))
    f = review["fueling"]
    if f["rides"]:
        lines.append(f"骑行补给：{f['rides']} 次骑行，{f['rides_with_cgm']} 次有血糖数据，{f['rides_with_low']} 次出现低血糖；"
                     f"需要补给的 {f['long_rides']} 次里 {f['long_rides_without_intake_log']} 次没记录。{f['notice']}")
    records = review["power_records"]
    if records:
        lines.append("功率新纪录（近一年）：" + "，".join(
            f"{WINDOW_NAMES[str(x['window_s'])]} {x['watts']:.0f} W" for x in records))
    else:
        lines.append("功率新纪录：" + ("未计算" if records is None else "本周没有"))
    steady = review.get("consistency")
    if steady and steady["assessed_weeks"]:
        lines.append(f"规律性：{steady['assessed_weeks']} 个可评估周达标 {round(100 * steady['met_rate'])}%，"
                     f"连续达标 {steady['streak']} 周")
    else:
        lines.append("规律性：数据不足")
    tense = review.get("tension")
    if tense:
        mean = tense["mean_minutes"]
        lines.append(f"{display_name()}：{tense['days']} 天有数据，日均中度 {mean['moderate']} 分钟、高 {mean['high']} 分钟，"
                     f"{display_name()}偏高的日子 {tense['tense_days']} 天")
    else:
        lines.append(f"{display_name()}：数据不足")
    focus = review["next_focus"]
    lines.append(f"下周重点（候选规则，未验证）：{focus['plan']}")
    return "\n".join(lines)


def build_review(connection: sqlite3.Connection, week_start: date, snapshot: Callable = training_snapshot) -> str:
    review = compose(connection, week_start, snapshot)
    text = render(review)
    with connection:
        connection.execute(DDL)
        connection.execute(
            "INSERT INTO weekly_reviews VALUES (?,?,?,?,?,NULL) ON CONFLICT(week_start) DO UPDATE SET"
            " content_json=excluded.content_json, text=excluded.text, algorithm_version=excluded.algorithm_version,"
            " computed_at=excluded.computed_at",
            (week_start.isoformat(), json.dumps(review, ensure_ascii=False), text, REVIEW_ALGORITHM,
             datetime.now(timezone.utc).isoformat()))
    return text


def unsent(connection: sqlite3.Connection, week_start: date) -> bool:
    return bool(_query(connection, "SELECT 1 FROM weekly_reviews WHERE week_start=? AND notified_at IS NULL",
                       (week_start.isoformat(),)))


def notify_once(connection: sqlite3.Connection, week_start: date) -> str:
    """The stored text the first time, '' afterwards."""
    with connection:
        changed = connection.execute("UPDATE weekly_reviews SET notified_at=? WHERE week_start=? AND notified_at IS NULL",
                                     (datetime.now(timezone.utc).isoformat(), week_start.isoformat())).rowcount
        if not changed:
            return ""
        return connection.execute("SELECT text FROM weekly_reviews WHERE week_start=?",
                                  (week_start.isoformat(),)).fetchone()[0]


def read_reviews(connection: sqlite3.Connection, limit: int = 12) -> list[dict]:
    rows = _query(connection, "SELECT content_json, text, computed_at FROM weekly_reviews ORDER BY week_start DESC LIMIT ?",
                  (limit,))
    return [{**json.loads(r[0]), "text": r[1], "computed_at": r[2]} for r in rows]

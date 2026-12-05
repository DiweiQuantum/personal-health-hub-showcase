"""Deterministic morning data brief (no AI). Used when the AI coach is not configured or its
call failed, so the morning message always arrives. P3 adds one clearly labelled candidate
training line; automatic escalation remains disabled until validated.
"""
from __future__ import annotations

import sqlite3
from datetime import date, datetime, timedelta, timezone

from ..coach.training import advice_line, training_snapshot
from .tools import ToolContext, get_daily_health, get_overview, get_sessions

SPORT_ZH = {"ride": "骑行", "run": "跑步", "swim": "游泳", "walk": "步行", "row": "划船", "strength": "力量",
            "other": "其他", "unknown": "未知"}


def _fmt(value, digits=0, unit=""):
    if value is None:
        return "—"
    return f"{value:.{digits}f}{unit}" if isinstance(value, (int, float)) else str(value)


def _latest(items: list[dict], field: str):
    for item in reversed(items):
        if item.get(field) is not None:
            return item[field], item["date_local"], (item.get("sources") or {}).get(field)
    return None, None, None


def healthkit_sync_note(connection: sqlite3.Connection, now: datetime | None = None, stale_hours: float = 36) -> str | None:
    """A line for the morning message when the phone has not uploaded for a while; None otherwise."""
    try:
        last = connection.execute("SELECT MAX(committed_at) FROM healthkit_raw_batches").fetchone()[0]
    except sqlite3.Error:
        return None
    if not last:
        return None
    then = datetime.fromisoformat(str(last).replace(" ", "T")).replace(tzinfo=timezone.utc)
    hours = ((now or datetime.now(timezone.utc)) - then).total_seconds() / 3600
    if hours <= stale_hours:
        return None
    return f"注意：手机健康数据已 {hours / 24:.1f} 天没有同步，恢复和血糖数据可能不是最新的。打开 App 会自动同步。"


def build_brief(connection: sqlite3.Connection, today: date, reason: str) -> str:
    ctx = ToolContext(today=today, run_id=None)
    overview = get_overview(connection, {}, ctx)
    blocks = {b["name"]: b for b in overview["blocks"]}
    lines = [f"晨间数据简报 {today.isoformat()}", f"（{reason}；下文先列事实，最后一行是未验证候选建议）", ""]
    note = healthkit_sync_note(connection)
    if note:
        lines += [note, ""]

    load = blocks.get("training_load")
    if load:
        latest = load["latest"]
        lines.append(f"负荷（截至 {latest['date']}）：CTL {latest['ctl']}，ATL {latest['atl']}，TSB {latest['tsb']}"
                     f"；28 天前 CTL {_fmt(load.get('ctl_28_days_ago'), 1)}")
        weeks = load.get("weekly") or []
        if weeks:
            lines.append("近 4 周（每周 次数/TRIMP）：" + "，".join(f"{w['sessions']}/{_fmt(w['trimp'])}" for w in weeks))

    yesterday = (today - timedelta(days=1)).isoformat()
    sessions = get_sessions(connection, {"days": 7, "limit": 30}, ctx)["items"]
    recent = [s for s in sessions if s["date"] in (yesterday, today.isoformat())]
    if recent:
        parts = []
        for s in recent:
            detail = [f"{int(s.get('minutes', 0))} 分钟"]
            if s.get("np_w"):
                detail.append(f"NP {int(s['np_w'])} W")
            if s.get("avg_hr"):
                detail.append(f"心率 {int(s['avg_hr'])}")
            if s.get("trimp"):
                detail.append(f"TRIMP {int(s['trimp'])}")
            parts.append(f"{s['date'][5:]} {SPORT_ZH.get(s['sport'], s['sport'])}（{'，'.join(detail)}）")
        lines.append("昨天和今天：" + "；".join(parts))
    else:
        lines.append(f"昨天和今天：没有运动记录（最近 7 天共 {len(sessions)} 次）")

    daily = get_daily_health(connection, {"days": 14}, ctx)["items"]
    recovery = []
    for field, label, digits, unit, scale in (("resting_hr", "静息心率", 0, "", 1), ("hrv_sdnn_ms", "HRV SDNN", 0, " ms", 1),
                                              ("hrv_rmssd_ms", "HRV rMSSD", 0, " ms", 1)):
        value, day, source = _latest(daily, field)
        if value is None:
            continue
        age = (today - date.fromisoformat(day)).days
        stale = f"，已过期 {age} 天" if age > 2 else ""
        recovery.append(f"{label} {_fmt(value * scale, digits, unit)}（{day[5:]}{stale}）")
    for metric, label in (("baseline_restingHR", "静息心率"), ("baseline_hrvSDNN", "HRV")):
        b = blocks.get(metric)
        if b and b.get("position") in ("above", "within", "below"):
            pos = {"above": "高于", "within": "处在", "below": "低于"}[b["position"]]
            age = b.get("days_since_latest") or 0
            stale = f"，已过期 {age} 天" if age > 2 else ""
            recovery.append(f"{label}{pos}个人基线范围（{b['latest_date'][5:]}{stale}）")
    lines.append("恢复：" + ("；".join(recovery) if recovery else "最近 14 天没有恢复数据"))

    # Last night = the sleep counted to today's date (wake-up day). Never present an older night as last night.
    tonight = next((i for i in daily if i["date_local"] == today.isoformat() and i.get("sleep_h") is not None), None)
    if tonight:
        stages = ""
        if tonight.get("sleep_deep_h") is not None and tonight.get("sleep_rem_h") is not None:
            stages = f"，深睡 {tonight['sleep_deep_h']:.1f}，REM {tonight['sleep_rem_h']:.1f}"
        source = (tonight.get("sources") or {}).get("sleep_h", "")
        lines.append(f"昨晚睡眠：{tonight['sleep_h']:.1f} 小时{stages}（来源 {source.split(':')[0] or '未知'}）")
    else:
        value, day, _ = _latest(daily, "sleep_h")
        last = f"最近一次是 {day[5:]}，{value:.1f} 小时" if value is not None else "最近 14 天没有睡眠数据"
        lines.append(f"昨晚睡眠：尚未同步（{last}）")

    # glucose: yesterday's full day (today is still partial at 06:30); else the latest day, labelled
    g = next((i for i in daily if i["date_local"] == yesterday and i.get("glucose_mean") is not None), None)
    if g is None:
        value, day, _ = _latest(daily, "glucose_mean")
        g = next((i for i in daily if i["date_local"] == day), None) if value is not None else None
    if g is not None:
        partial = "，当天未结束" if g["date_local"] == today.isoformat() else ""
        sensor = "；传感器启动 24 小时内，读数（尤其低值）可能偏差较大" if (g.get("sources") or {}).get("glucose_flags") else ""
        lines.append(f"血糖（{g['date_local'][5:]}{partial}）：均值 {_fmt(g['glucose_mean'])} mg/dL，70–180 占 {_fmt(g.get('tir_70_180'))}%，"
                     f"<70 占 {_fmt(g.get('tbr_70'), 1)}%，覆盖 {_fmt((g.get('glucose_coverage') or 0) * 100)}%{sensor}")

    coverage = blocks.get("data_coverage") or {}
    if not coverage.get("healthkit_upload_batches"):
        lines.append("数据缺口：iPhone 健康数据还没上传到中枢")
    _, _, advice = training_snapshot(connection, today)
    lines.append(advice_line(advice))
    return "\n".join(lines)

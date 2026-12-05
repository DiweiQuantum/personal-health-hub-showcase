"""Weekly load target -> workouts for the next 7 days; pushed to the intervals.icu calendar only after the user
confirms. custom_unvalidated: a candidate rule set, not coaching or medical advice.

Weekly target (Monday-Sunday), in the hub's TRIMP units
  CTL is the 42-day exponential mean of daily TRIMP, so with a = exp(-1/42) a week of constant daily load L moves
  it by (L - CTL0)(1 - a^7). Raising CTL by G in a week therefore needs
      weekly TRIMP = 7 x (CTL0 + G / (1 - a^7))          (about 7 x CTL0 + 45.6 x G)
  G = the LOWER end of the mode's range (coach.training.TARGET_CTL_GROWTH); CTL0 = CTL at the end of last week.
  Ceiling on a build week: the target is the smaller of that figure and the cap
      cap = CAP_FACTOR[mode] x mean actual weekly load of the 4 weeks before
  (conservative 1.05, standard 1.10, aggressive 1.15; the user chose 1.15 on 2026-11-25 and the lower modes were
  scaled below it). The factors follow the acute:chronic workload ratio
  convention of about 1.0-1.3 (Hulin et al. 2016, Br J Sports Med 50:231; Gabbett 2016, Br J Sports Med 50:273).
  They are a general convention, NOT a validated personal threshold. If one of those 4 weeks has no load the
  mean still covers 4 weeks, and the cap is not allowed below the median week of the last 8.
  Deload week (no calendar rule): 60 % of the mean actual load of the three weeks before, no hard sessions, when
      - the 3 weeks before were all build weeks whose actual load reached BUILD_MET (80 %) of that week's final
        target. A missed week, or a deload week, restarts the count; or
      - TSB was below the athlete's own TSB_PERCENTILE (10th) percentile on TSB_DAYS (3) consecutive days (early
        deload). The percentile is taken over the TSB_WINDOW_DAYS (180) before the run, at least TSB_MIN_VALUES of
        them, from derived_daily_load as it is, so it follows whatever load unit that table uses (a fixed figure
        such as -25 belongs to TSS and does not transfer to TRIMP). Two TSB deloads are separated by at least
        TSB_SPACING (2) non-deload weeks. TSB is a secondary signal: HRV, resting HR and sleep brake daily. A run completed between
        Monday and Wednesday turns that week into a deload from that day; one completed from Thursday to Sunday
        applies to the next week. The two windows do not overlap, so one completion day counts for one week; or
      - a deload week is recorded.
    Past weeks are re-derived from the recorded load over HISTORY_TARGET_WEEKS with the current mode.
  A recorded race week: nothing is scheduled.

Spreading it
  days      weekdays ridden in at least 2 of the last 4 weeks (else the 3 most frequent)
  intensity hard and easy alternate; two hard sessions are never on consecutive days; hard weighs HARD_WEIGHT
  minutes   load / personal TRIMP per minute (median of rides in the last 8 weeks; hard = x HARD_RATE, assumed),
            rounded down to 5, never longer than the longest ride of those 8 weeks; under 30 min is dropped
  ceiling   done + already pushed + planned never exceeds the weekly target; a shortfall is reported, not forced
Each morning: a brake (including a warning-level body alert) turns today into 30 min recovery, recorded illness
or injury into rest; the missed load is spread over the remaining days within the same ceiling.
"""
from __future__ import annotations

import hashlib
import json
import math
import sqlite3
from datetime import date, datetime, timedelta, timezone
from statistics import fmean, median
from typing import Any, Callable, Protocol
from zoneinfo import ZoneInfo

from ..coach.training import training_snapshot
from .core import percentile
from .power_curve import current_ftp

PLAN_ALGORITHM = "training-plan-v2"
EVIDENCE = "custom_unvalidated"
MARKER = "phh-plan"
TAG = "[PHH-PLAN]"
HORIZON_DAYS = 7
CTL_TAU = 42.0
CAP_FACTOR = {"conservative": 1.05, "standard": 1.10, "aggressive": 1.15}   # see the module docstring
DELOAD_FACTOR = 0.6
BUILD_WEEKS, BUILD_MET = 3, 0.8
TSB_PERCENTILE, TSB_DAYS = 0.10, 3
TSB_WINDOW_DAYS, TSB_MIN_VALUES = 180, 60
TSB_SPACING = 2               # non-deload weeks required between two TSB deloads
TSB_LAST_WEEKDAY = 2           # Wednesday: later completions deload the next week
HISTORY_TARGET_WEEKS = 26
HARD_WEIGHT, HARD_RATE, RECOVERY_RATE = 1.3, 1.35, 0.7
MIN_MINUTES, RECOVERY_MINUTES = 30, 30
RATE_MIN_RIDES, HISTORY_WEEKS = 5, 8
HKT = ZoneInfo("Asia/Hong_Kong")
DDL = ("CREATE TABLE IF NOT EXISTS training_plan_drafts(date_local TEXT PRIMARY KEY, content_json TEXT NOT NULL,"
       " content_hash TEXT NOT NULL, status TEXT NOT NULL CHECK(status IN ('draft','pushed','withdrawn')),"
       " remote_id TEXT, updated_at TEXT NOT NULL)")
STATE_DDL = "CREATE TABLE IF NOT EXISTS training_plan_state(id INTEGER PRIMARY KEY CHECK(id=1), summary_json TEXT NOT NULL)"
HISTORY_DDL = ("CREATE TABLE IF NOT EXISTS training_plan_history(issued TEXT PRIMARY KEY, summary_json TEXT NOT NULL)")
REASONS = {"brake_rest": "教练规则判定休息，不排课。", "race_week": "赛事周，保留现有安排，不排课。",
           "insufficient_data": "近 3 天没有 HRV 和静息心率，或没有负荷数据，不排课。",
           "week_done": "本周剩下的目标量不够再排一节 30 分钟以上的课。", "no_routine": "最近 4 周没有骑行记录，无法确定排课日。", "no_load_rate": "近 8 周带负荷的骑行不足 5 次，无法换算时长。"}


class CalendarClient(Protocol):
    def list_events(self, oldest: str, newest: str) -> list[dict]: ...
    def create_event(self, event: dict) -> str: ...
    def delete_event(self, event_id: str) -> None: ...


def _query(connection, sql, args=()) -> list:
    try:
        return [tuple(r) for r in connection.execute(sql, args).fetchall()]
    except sqlite3.OperationalError as exc:
        if str(exc).startswith("no such table:"):
            return []
        raise


def target_load(ctl0: float, growth: float) -> float:
    return 7 * (ctl0 + growth / (1 - math.exp(-7 / CTL_TAU)))


def _loads(connection, first: date, last: date) -> dict[date, tuple[float, float]]:
    return {date.fromisoformat(d): (t or 0.0, c) for d, t, c in _query(
        connection, "SELECT date_local, trimp, ctl FROM derived_daily_load WHERE date_local BETWEEN ? AND ?",
        (first.isoformat(), last.isoformat()))}


def week_target(connection, monday: date, growth: float, ctl0: float, deload: bool, mode: str = "aggressive",
                projected: dict[date, float] | None = None) -> dict[str, Any]:
    """projected: {week start: load} replaces a not-yet-finished week when previewing the week after it."""
    prior = _loads(connection, monday - timedelta(weeks=8), monday - timedelta(days=1))
    every = []
    for w in range(1, 9):
        start = monday - timedelta(weeks=w)
        every.append((projected or {}).get(start, sum(prior.get(start + timedelta(days=i), (0, 0))[0] for i in range(7))))
    weeks = every[:4]
    formula, cap = target_load(ctl0, growth), None
    if deload:
        base = fmean(weeks[:3]) if any(weeks[:3]) else 7 * ctl0
        value = DELOAD_FACTOR * base
    else:
        cap = CAP_FACTOR[mode] * fmean(weeks)
        if min(weeks) <= 0:                      # a gap in the last 4 weeks must not crush the target
            cap = max(cap, median(every))
        value = min(formula, cap)
    recent = fmean(weeks) if any(weeks) else None
    return {"formula_trimp": None if formula is None else round(formula, 1),
            "cap_trimp": None if cap is None else round(cap, 1), "capped": cap is not None and cap < formula,
            "cap_factor": None if deload else CAP_FACTOR[mode], "week_start": monday.isoformat(), "deload": deload, "ctl_start": round(ctl0, 1), "ctl_growth": growth,
            "target_trimp": round(value, 1), "recent_4wk_mean_trimp": None if recent is None else round(recent, 1),
            "target_over_recent": None if not recent else round(value / recent, 2)}


def tsb_run(connection, first_end: date, last_end: date) -> bool:
    """TSB_DAYS consecutive days below the personal percentile, the run ending on a day in [first_end, last_end]."""
    values = {date.fromisoformat(d): v for d, v in _query(
        connection, "SELECT date_local, tsb FROM derived_daily_load WHERE tsb IS NOT NULL AND date_local BETWEEN ? AND ?",
        ((first_end - timedelta(days=TSB_DAYS - 1 + TSB_WINDOW_DAYS)).isoformat(), last_end.isoformat()))}
    for n in range((last_end - first_end).days + 1):
        run = [first_end + timedelta(days=n - i) for i in range(TSB_DAYS)]
        if not all(d in values for d in run):
            continue
        start = min(run)
        history = [v for d, v in values.items() if start - timedelta(days=TSB_WINDOW_DAYS) <= d < start]
        if len(history) >= TSB_MIN_VALUES and all(values[d] < percentile(history, TSB_PERCENTILE) for d in run):
            return True
    return False


def deload_reason(connection, monday: date, today: date, growth: float, mode: str,
                  projected: dict[date, float] | None = None) -> str | None:
    """Why the week starting `monday` is a deload week: "tsb", "three_build_weeks" or None. Earlier weeks are
    replayed in order from the recorded (or, for an unfinished week, projected) load."""
    first = monday - timedelta(weeks=HISTORY_TARGET_WEEKS)
    loads = _loads(connection, first - timedelta(weeks=1), monday - timedelta(days=1))
    streak, since_tsb = 0, TSB_SPACING          # non-deload weeks since the last TSB deload
    for n in range(HISTORY_TARGET_WEEKS + 1):
        start = first + timedelta(weeks=n)
        # runs completed from last Thursday to this Wednesday belong to this week
        earliest = start - timedelta(days=7 - TSB_LAST_WEEKDAY - 1)
        latest = min(today, start + timedelta(days=TSB_LAST_WEEKDAY))
        reason = "tsb" if since_tsb >= TSB_SPACING and earliest <= latest and tsb_run(connection, earliest, latest) else \
            "three_build_weeks" if streak >= BUILD_WEEKS else None
        if start == monday:
            return reason
        before = [d for d in loads if d < start]
        if not before:
            continue
        actual = (projected or {}).get(start, sum(loads.get(start + timedelta(days=i), (0, 0))[0] for i in range(7)))
        if reason:
            streak = 0
            if reason == "tsb":
                since_tsb = 0
        else:
            since_tsb += 1
            target = week_target(connection, start, growth, loads[max(before)][1], False, mode, projected)["target_trimp"]
            streak = streak + 1 if actual > 0 and actual >= BUILD_MET * target else 0
    return None


def ride_history(connection, today: date) -> dict[str, Any]:
    rows = _query(connection, "SELECT date_local, duration_s, trimp_banister FROM derived_session_features"
                  " WHERE sport='ride' AND date_local>=? AND date_local<?",
                  ((today - timedelta(weeks=HISTORY_WEEKS)).isoformat(), today.isoformat()))
    rides = [(date.fromisoformat(d), s / 60, t) for d, s, t in rows if s and s >= 1200]
    recent = [d for d, _, _ in rides if d >= today - timedelta(weeks=4)]
    weeks_by_day: dict[int, set] = {}
    for d in recent:
        weeks_by_day.setdefault(d.weekday(), set()).add((today - d).days // 7)
    usual = sorted(wd for wd, w in weeks_by_day.items() if len(w) >= 2)
    if not usual:
        usual = sorted(sorted(weeks_by_day, key=lambda wd: (-len(weeks_by_day[wd]), wd))[:3])
    rates = [t / m for _, m, t in rides if t and t > 0]
    return {"usual": usual, "rate": median(rates) if len(rates) >= RATE_MIN_RIDES else None,
            "longest": max((m for _, m, _ in rides), default=0)}


def intensities(days: list[date], deload: bool, previous_hard: date | None) -> dict[date, str]:
    out, last_hard, last_kind = {}, previous_hard, None
    for day in days:
        hard = not deload and last_kind != "hard" and (last_hard is None or (day - last_hard).days > 1)
        out[day] = last_kind = "hard" if hard else "endurance"
        if hard:
            last_hard = day
    return out


def _steps(minutes: int, kind: str) -> list[dict[str, Any]]:
    def step(name, mins, low, high):
        return {"name": name, "minutes": mins, "low_pct": low, "high_pct": high}

    if kind == "recovery":
        return [step("恢复", minutes, 45, 55)]
    warm, cool = min(10, minutes // 4), min(5, minutes // 6)
    main = minutes - warm - cool
    middle = [step("耐力", main, 60, 70)]
    if kind == "hard":
        reps = max(1, min(4, main // 15))
        work = min(10, main - 5) if main < 15 else 10
        middle = [s for _ in range(reps) for s in (step("阈值", work, 91, 100), step("间歇恢复", 5, 50, 55))]
        left = main - reps * (work + 5)
        if left > 0:
            middle.append(step("耐力", left, 60, 70))
    return [step("热身", warm, 50, 60), *middle, step("放松", cool, 45, 55)]


NAMES = {"hard": "阈值间歇", "endurance": "耐力骑行", "recovery": "恢复骑行"}


def _workout(day: date, minutes: int, kind: str, ftp: dict | None, trimp: float | None) -> dict[str, Any]:
    steps = _steps(minutes, kind)
    if ftp:
        for s in steps:
            s["low_w"], s["high_w"] = round(ftp["watts"] * s["low_pct"] / 100), round(ftp["watts"] * s["high_pct"] / 100)
    return {"date": day.isoformat(), "kind": kind, "name": NAMES[kind], "minutes": minutes,
            "planned_trimp": None if trimp is None else round(trimp, 1), "steps": steps, "ftp": ftp}


def busy_days(connection: sqlite3.Connection, first: date, last: date) -> set[date]:
    out = set()
    for (start,) in _query(connection, "SELECT start_time_utc FROM calendar_events"):
        try:
            moment = datetime.fromisoformat(str(start).replace("Z", "+00:00"))
        except ValueError:
            continue
        day = (moment if moment.tzinfo else moment.replace(tzinfo=timezone.utc)).astimezone(HKT).date()
        if first <= day <= last:
            out.add(day)
    return out


def _pushed(connection, first: date, last: date) -> dict[date, dict]:
    return {date.fromisoformat(d): json.loads(c) for d, c in _query(
        connection, "SELECT date_local, content_json FROM training_plan_drafts WHERE status='pushed' AND date_local BETWEEN ? AND ?",
        (first.isoformat(), last.isoformat()))}


def build_plan(connection: sqlite3.Connection, today: date, snapshot: Callable = training_snapshot,
               include_today_load: bool = True) -> dict[str, Any]:
    """include_today_load=False replays a morning: today's own recorded load is ignored."""
    _, inputs, advice = snapshot(connection, today)
    status, decision = advice["status"], advice["decision"]
    out: dict[str, Any] = {
        "algorithm": PLAN_ALGORITHM, "evidence_level": EVIDENCE, "today": today.isoformat(),
        "coach": {"status": status, "decision": decision, "plan": advice["plan"],
                  "reasons": advice.get("brake_reasons", [])},
        "workouts": [], "weeks": [], "reason": None, "reason_text": None, "pushed_conflict": False}

    def stop(reason: str) -> dict[str, Any]:
        out.update(reason=reason, reason_text=REASONS[reason])
        return out

    ftp = current_ftp(connection, today)
    horizon = [today + timedelta(days=i) for i in range(HORIZON_DAYS)]
    busy = busy_days(connection, today, horizon[-1])
    monday = today - timedelta(days=today.weekday())
    pushed = _pushed(connection, monday, horizon[-1])
    history = ride_history(connection, today)
    loads = _loads(connection, monday - timedelta(days=14), today)
    trained_today = include_today_load and loads.get(today, (0, 0))[0] > 0
    braked = status == "brake"
    recovery_load = None
    if braked:
        out["pushed_conflict"] = today in pushed and pushed[today]["kind"] != "recovery"
        # rest only for recorded illness / injury; any other brake becomes recovery (the plan has its own zones)
        unwell = bool({"illness", "injury"} & set(advice.get("brake_reasons", [])))
        if not unwell and today not in busy and today not in pushed and not trained_today:
            recovery_load = None if not history["rate"] else RECOVERY_MINUTES * history["rate"] * RECOVERY_RATE
            out["workouts"].append(_workout(today, RECOVERY_MINUTES, "recovery", ftp, recovery_load))
        elif unwell:
            return stop("brake_rest")
    if status == "insufficient_data":
        return stop("insufficient_data")
    if inputs.get("race_week") is True:
        return out if out["workouts"] else stop("race_week")
    before = [d for d in loads if d < monday]
    if not before:
        return out if out["workouts"] else stop("insufficient_data")
    if not history["usual"]:
        return out if out["workouts"] else stop("no_routine")
    if not history["rate"]:
        return out if out["workouts"] else stop("no_load_rate")

    growth = advice["target_ctl_growth"]["min"]
    ctl0 = loads[max(before)][1]
    previous_hard = None
    projected: dict[date, float] = {}
    for index, start in enumerate((monday, monday + timedelta(days=7))):
        week = [start + timedelta(days=i) for i in range(7)]
        if index and week[0] > horizon[-1]:
            break
        mode = advice.get("mode", "aggressive")
        why = "recorded" if inputs.get("deload_week") is True and index == 0 else \
            deload_reason(connection, start, today, growth, mode, projected)
        info = {**week_target(connection, start, growth, ctl0, why is not None, mode, projected), "deload_reason": why}
        usual = [d for d in week if d.weekday() in history["usual"]]
        kinds = intensities(usual, info["deload"], previous_hard)
        previous_hard = max((d for d, k in kinds.items() if k == "hard"), default=previous_hard)
        done = sum(loads.get(d, (0, 0))[0] for d in week if d < today or (d == today and include_today_load))
        committed = sum(w.get("planned_trimp") or 0 for d, w in pushed.items() if d in week and d >= today)
        if today in week and recovery_load:
            committed += recovery_load
        open_days = [d for d in usual if d >= today and d not in busy and d not in pushed
                     and not (d == today and (braked or trained_today))]
        remaining = max(0.0, info["target_trimp"] - done - committed)
        rates = {d: history["rate"] * (HARD_RATE if kinds[d] == "hard" else 1.0) for d in open_days}

        def shares(days):
            weight = {d: HARD_WEIGHT if kinds[d] == "hard" else 1.0 for d in days}
            return {d: int(min(remaining * weight[d] / sum(weight.values()) / rates[d], history["longest"]) // 5 * 5)
                    for d in days}

        # a small remainder goes to fewer days instead of being dropped from every day
        while open_days and min(shares(open_days).values()) < MIN_MINUTES:
            open_days = open_days[:-1]
        minutes_by_day = shares(open_days)
        planned = 0.0
        for day in open_days:
            rate, minutes = rates[day], minutes_by_day[day]
            planned += minutes * rate
            if day in horizon:
                out["workouts"].append(_workout(day, minutes, kinds[day], ftp, minutes * rate))
        total = done + committed + planned
        projected[start] = total
        out["weeks"].append({**info, "done_trimp": round(done, 1), "committed_trimp": round(committed, 1),
                             "planned_trimp": round(planned, 1),
                             "shortfall_trimp": round(max(0.0, info["target_trimp"] - total), 1)})
        if not info["deload"]:
            ctl0 += growth          # projected, only used to preview next week
    out["workouts"].sort(key=lambda w: w["date"])
    if not out["workouts"]:
        return stop("week_done")
    return out


def _hash(content: dict) -> str:
    return hashlib.sha256(json.dumps(content, sort_keys=True, ensure_ascii=False).encode()).hexdigest()[:16]


def drafts(connection: sqlite3.Connection, today: date) -> list[dict[str, Any]]:
    rows = _query(connection, "SELECT date_local, content_json, content_hash, status FROM training_plan_drafts"
                  " WHERE date_local>=? ORDER BY date_local", (today.isoformat(),))
    return [{**json.loads(r[1]), "content_hash": r[2], "status": r[3]} for r in rows]


def save_drafts(connection: sqlite3.Connection, today: date, snapshot: Callable = training_snapshot) -> dict[str, Any]:
    """Replace unpushed drafts from today on; pushed days are never overwritten."""
    result = build_plan(connection, today, snapshot)
    now = datetime.now(timezone.utc).isoformat()
    with connection:
        connection.execute(DDL)
        connection.execute("DELETE FROM training_plan_drafts WHERE date_local>=? AND status!='pushed'", (today.isoformat(),))
        for w in result["workouts"]:
            connection.execute("INSERT OR IGNORE INTO training_plan_drafts VALUES (?,?,?,'draft',NULL,?)",
                               (w["date"], json.dumps(w, ensure_ascii=False), _hash(w), now))
    summary = {k: result[k] for k in ("today", "coach", "weeks", "reason", "reason_text", "pushed_conflict")}
    with connection:
        connection.execute(STATE_DDL)
        connection.execute("INSERT OR REPLACE INTO training_plan_state VALUES (1,?)", (json.dumps(summary, ensure_ascii=False),))
        # one row per issuing day: past weekly targets stay available (weekly consistency reads them)
        connection.execute(HISTORY_DDL)
        connection.execute("INSERT OR REPLACE INTO training_plan_history VALUES (?,?)",
                           (today.isoformat(), json.dumps(summary, ensure_ascii=False)))
    return {**result, "drafts": drafts(connection, today)}


def last_summary(connection: sqlite3.Connection, today: date) -> dict[str, Any] | None:
    """The stored summary of today's generation; an older day's is not shown."""
    rows = _query(connection, "SELECT summary_json FROM training_plan_state WHERE id=1")
    summary = json.loads(rows[0][0]) if rows else None
    return summary if summary and summary.get("today") == today.isoformat() else None


def event_payload(workout: dict) -> dict[str, Any]:
    lines = [f"- {s['name']} {s['minutes']}m {s['low_pct']}-{s['high_pct']}%" for s in workout["steps"]]
    return {"category": "WORKOUT", "type": "Ride", "start_date_local": f"{workout['date']}T00:00:00",
            "name": f"{TAG} {workout['name']}", "moving_time": workout["minutes"] * 60,
            "description": "\n".join(lines), "external_id": f"{MARKER}-{workout['date']}"}


def _ours(events: list[dict], day: str) -> list[dict]:
    return [e for e in events if e.get("external_id") == f"{MARKER}-{day}"]


def push_plan(connection: sqlite3.Connection, client: CalendarClient, day: str, content_hash: str, today: date) -> dict:
    """Raises ValueError: unknown_draft, draft_changed, past_day, brake_active."""
    rows = _query(connection, "SELECT content_json, content_hash, status, remote_id FROM training_plan_drafts"
                  " WHERE date_local=?", (day,))
    if not rows:
        raise ValueError("unknown_draft")
    content, stored, status, remote = tuple(rows[0])
    if stored != content_hash:
        raise ValueError("draft_changed")
    if status == "pushed":
        return {"date": day, "status": "pushed", "remote_id": remote, "created": False}
    if date.fromisoformat(day) < today:
        raise ValueError("past_day")
    workout = json.loads(content)
    # a brake raised after drafting wins over an older endurance draft
    if workout["kind"] != "recovery" and training_snapshot_status(connection, today) == "brake":
        raise ValueError("brake_active")
    existing = _ours(client.list_events(day, day), day)
    remote = str(existing[0]["id"]) if existing else str(client.create_event(event_payload(workout)))
    with connection:
        connection.execute("UPDATE training_plan_drafts SET status='pushed', remote_id=?, updated_at=? WHERE date_local=?",
                           (remote, datetime.now(timezone.utc).isoformat(), day))
    return {"date": day, "status": "pushed", "remote_id": remote, "created": not existing}


def training_snapshot_status(connection: sqlite3.Connection, today: date) -> str | None:
    try:
        return training_snapshot(connection, today)[2]["status"]
    except sqlite3.OperationalError:
        return None


def withdraw(connection: sqlite3.Connection, client: CalendarClient, day: str) -> dict:
    """Delete the events tagged by us for that day; nothing else is ever deleted."""
    if not _query(connection, "SELECT 1 FROM training_plan_drafts WHERE date_local=?", (day,)):
        raise ValueError("unknown_draft")
    removed = 0
    for event in _ours(client.list_events(day, day), day):
        client.delete_event(str(event["id"]))
        removed += 1
    with connection:
        connection.execute("UPDATE training_plan_drafts SET status='withdrawn', remote_id=NULL, updated_at=?"
                           " WHERE date_local=?", (datetime.now(timezone.utc).isoformat(), day))
    return {"date": day, "status": "withdrawn", "removed": removed}

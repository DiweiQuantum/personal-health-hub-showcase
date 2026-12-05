"""Daily HRV from the raw heartbeat series (HKHeartbeatSeriesSample), custom_unvalidated.

Each series is a list of beat times in seconds from its start; precededByGap ("gap") marks a beat whose preceding
interval is unknown. Intervals are cleaned (gaps; outside RR_MIN..RR_MAX ms; more than ECTOPIC away from the last
accepted interval = ectopic or artefact); a series that loses more than MAX_REMOVED of its intervals, or keeps fewer
than MIN_INTERVALS, is not used. RMSSD only pairs intervals that were neighbours in the recording.

Series are grouped as asleep, awake_quiet or other. The headline daily figure is the median ln RMSSD of the night
(the night belongs to the wake day, as for sleep). The parsing was checked against Apple's own SDNN (agreement();
2026-11-26: 2411 series over 45 days, r = 0.94, median difference 0). Scores and alerts use the nightly figure and
body pressure the awake-quiet series, each against its own baseline and only when that baseline is long enough;
otherwise Apple's SDNN with Apple's baseline. The two are never mixed in one comparison.
"""
from __future__ import annotations

import json
import math
import sqlite3
from bisect import bisect_left, bisect_right
from collections import defaultdict
from datetime import date, datetime, timedelta, timezone
from statistics import fmean, median, stdev
from typing import Any, Iterable
from zoneinfo import ZoneInfo

ALGORITHM = "heartbeat-hrv-v1"
EVIDENCE = "custom_unvalidated"
TYPE = "HKDataTypeIdentifierHeartbeatSeries"
SDNN_TYPE = "HKQuantityTypeIdentifierHeartRateVariabilitySDNN"
SLEEP_TYPE = "HKCategoryTypeIdentifierSleepAnalysis"
STEPS_TYPE = "HKQuantityTypeIdentifierStepCount"
ASLEEP = {1, 3, 4, 5}
RR_MIN, RR_MAX = 300.0, 2000.0
ECTOPIC = 0.20
MAX_REMOVED = 0.20
MIN_INTERVALS = 20
QUIET_MAX_STEPS = 60.0           # within QUIET_WINDOW_S around an awake series
QUIET_WINDOW_S = 450
MIN_NIGHT_SERIES = 3
AGREEMENT_DAYS = 7
BASELINE_DAYS = 28
MIN_DAYTIME_BASELINE = 7         # days with awake-quiet series before pressure uses them
MAD_FLOOR_LN = 0.05
TZ = "Asia/Hong_Kong"
DDL = ("CREATE TABLE IF NOT EXISTS derived_heartbeat_series(uuid TEXT PRIMARY KEY, date_local TEXT NOT NULL, start REAL NOT NULL,"
       " context TEXT NOT NULL, intervals INTEGER NOT NULL, removed_ratio REAL NOT NULL, used INTEGER NOT NULL, rmssd REAL,"
       " ln_rmssd REAL, sdnn REAL, mean_hr REAL, algorithm_version TEXT NOT NULL)",
       "CREATE TABLE IF NOT EXISTS derived_hrv_beats_daily(date_local TEXT PRIMARY KEY, night_series INTEGER NOT NULL,"
       " night_ln_rmssd REAL, night_rmssd REAL, night_sdnn REAL, quiet_series INTEGER NOT NULL, quiet_ln_rmssd REAL,"
       " series INTEGER NOT NULL, rejected INTEGER NOT NULL, algorithm_version TEXT NOT NULL, computed_at TEXT NOT NULL)")


def clean(beats: list[tuple[float, bool]]) -> tuple[list[tuple[int, float]], int]:
    """([(beat index, RR ms) accepted], number of intervals looked at). beats: [(seconds, preceded by gap)]."""
    accepted: list[tuple[int, float]] = []
    total, reference, rejected_run = 0, None, []
    for i in range(1, len(beats)):
        total += 1
        t, gap = beats[i]
        rr = (t - beats[i - 1][0]) * 1000.0
        if gap or not RR_MIN <= rr <= RR_MAX:
            reference = None if gap else reference
            continue
        if reference is not None and abs(rr - reference) / reference > ECTOPIC:
            rejected_run.append(rr)
            # three rejected in a row that agree with each other: the rate really changed, start again from them
            if len(rejected_run) >= 3 and max(rejected_run[-3:]) - min(rejected_run[-3:]) <= ECTOPIC * min(rejected_run[-3:]):
                reference, rejected_run = rr, []
            continue
        accepted.append((i, rr))
        reference, rejected_run = rr, []
    return accepted, total


def metrics(beats: list[tuple[float, bool]]) -> dict[str, Any]:
    accepted, total = clean(beats)
    removed = 1.0 if not total else 1 - len(accepted) / total
    out: dict[str, Any] = {"intervals": total, "removed_ratio": round(removed, 4), "used": False,
                           "rmssd": None, "ln_rmssd": None, "sdnn": None, "mean_hr": None}
    if removed > MAX_REMOVED or len(accepted) < MIN_INTERVALS:
        return out
    values = [rr for _, rr in accepted]
    pairs = [(b - a) ** 2 for (i, a), (j, b) in zip(accepted, accepted[1:]) if j == i + 1]
    if not pairs:
        return out
    rmssd = math.sqrt(fmean(pairs))
    out.update(used=True, rmssd=round(rmssd, 3), ln_rmssd=round(math.log(rmssd), 5) if rmssd > 0 else None,
               sdnn=round(stdev(values), 3), mean_hr=round(60000 / fmean(values), 2))
    return out


def _bodies(connection: sqlite3.Connection, kind: str, since: float) -> list[tuple[str, list[dict]]]:
    """(uuid, parts in order) of the newest complete, not deleted snapshot of each sample uploaded since `since`."""
    stamp = datetime.fromtimestamp(max(0.0, since), timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
    try:
        latest: dict[str, tuple[int, str]] = {}
        for uuid, snapshot, seq in connection.execute(
                "SELECT uuid, snapshot, committed_sequence FROM healthkit_raw_complete_snapshots WHERE type=?", (kind,)):
            if uuid not in latest or seq > latest[uuid][0]:
                latest[uuid] = (seq, snapshot)
        parts: dict[str, list[tuple[int, dict]]] = defaultdict(list)
        for uuid, snapshot, part, body in connection.execute(
                "SELECT uuid, snapshot, part, body_json FROM healthkit_raw_samples WHERE type=? AND part>=0 AND ingested_at>=?",
                (kind, stamp)):
            if latest.get(uuid, (0, None))[1] == snapshot:
                parts[uuid].append((part, json.loads(body)))
    except sqlite3.OperationalError:
        return []
    return [(uuid, [b for _, b in sorted(found, key=lambda x: x[0])]) for uuid, found in parts.items()]


def _night(start: float, zone: ZoneInfo) -> date:
    return (datetime.fromtimestamp(start, zone) - timedelta(hours=18)).date() + timedelta(days=1)


def ensure_tables(connection: sqlite3.Connection) -> None:
    for statement in DDL:
        connection.execute(statement)


def refresh(connection: sqlite3.Connection, dates: Iterable[date], tz: str = TZ) -> dict[str, int]:
    """Recompute the series and daily rows of these days (a series counts for its night when asleep, else its date)."""
    wanted = sorted(set(dates))
    if not wanted:
        return {"days": 0, "series": 0}
    zone = ZoneInfo(tz)
    since = datetime.combine(wanted[0] - timedelta(days=2), datetime.min.time(), zone).timestamp()
    series = []
    for uuid, parts in _bodies(connection, TYPE, since):
        start = parts[0].get("start")
        if not isinstance(start, (int, float)) or start < since:
            continue
        offset = parts[0].get("pointTimeBasis") != "utcEpochSeconds"
        beats = sorted((float(p["time"]) if offset else float(p["time"]) - start, bool(p.get("gap")))
                       for body in parts for p in body.get("points") or [])
        series.append((uuid, float(start), beats))
    sleep, steps = [], []
    if series:
        from .l2 import healthkit_window_bodies          # l2 -> scores -> this module
        until = datetime.combine(wanted[-1] + timedelta(days=2), datetime.min.time(), zone).timestamp()
        for _, b in healthkit_window_bodies(connection, [SLEEP_TYPE], since - 2 * 86400, until):
            if b.get("categoryValue") in ASLEEP and isinstance(b.get("start"), (int, float)):
                sleep.append((b["start"], b.get("end") or b["start"]))
        for _, b in healthkit_window_bodies(connection, [STEPS_TYPE], since - 86400, until):
            if isinstance(b.get("start"), (int, float)) and isinstance(b.get("value"), (int, float)):
                steps.append((b["start"], b["value"]))
    workouts = []
    try:
        for start_utc, duration in connection.execute("SELECT start_time_utc, duration_s FROM derived_session_features"):
            try:
                a = datetime.fromisoformat(str(start_utc).replace("Z", "+00:00"))
                workouts.append((a.timestamp(), a.timestamp() + float(duration)))
            except (ValueError, TypeError):
                continue
    except sqlite3.OperationalError:
        pass
    rows = []
    for uuid, start, beats in series:
        if any(a <= start < b for a, b in sleep):
            context, day = "asleep", _night(start, zone)
        else:
            day = datetime.fromtimestamp(start, zone).date()
            moving = sum(v for t, v in steps if abs(t - start) <= QUIET_WINDOW_S) > QUIET_MAX_STEPS
            context = "other" if moving or any(a <= start < b + 1800 for a, b in workouts) else "awake_quiet"
        if day in wanted:
            m = metrics(beats)
            rows.append((uuid, day.isoformat(), start, context, m["intervals"], m["removed_ratio"], int(m["used"]),
                         m["rmssd"], m["ln_rmssd"], m["sdnn"], m["mean_hr"], ALGORITHM))
    stamp = datetime.now(timezone.utc).isoformat()
    with connection:
        ensure_tables(connection)
        for day in wanted:
            key = day.isoformat()
            connection.execute("DELETE FROM derived_heartbeat_series WHERE date_local=?", (key,))
            connection.execute("DELETE FROM derived_hrv_beats_daily WHERE date_local=?", (key,))
            mine = [r for r in rows if r[1] == key]
            if not mine:
                continue
            connection.executemany("INSERT OR REPLACE INTO derived_heartbeat_series VALUES (?,?,?,?,?,?,?,?,?,?,?,?)", mine)
            night = [r for r in mine if r[3] == "asleep" and r[6] and r[8] is not None]
            quiet = [r for r in mine if r[3] == "awake_quiet" and r[6] and r[8] is not None]
            enough = len(night) >= MIN_NIGHT_SERIES
            connection.execute("INSERT INTO derived_hrv_beats_daily VALUES (?,?,?,?,?,?,?,?,?,?,?)", (
                key, len(night), round(median(r[8] for r in night), 5) if enough else None,
                round(median(r[7] for r in night), 3) if enough else None, round(median(r[9] for r in night), 3) if enough else None,
                len(quiet), round(median(r[8] for r in quiet), 5) if quiet else None, len(mine), sum(not r[6] for r in mine),
                ALGORITHM, stamp))
    return {"days": len({r[1] for r in rows}), "series": len(rows)}


def night_values(connection: sqlite3.Connection) -> dict[date, float]:
    """{wake day: median ln RMSSD} of the nights with enough series."""
    try:
        return {date.fromisoformat(r[0]): r[1] for r in connection.execute(
            "SELECT date_local, night_ln_rmssd FROM derived_hrv_beats_daily WHERE night_ln_rmssd IS NOT NULL").fetchall()}
    except sqlite3.OperationalError:
        return {}


def daytime(connection: sqlite3.Connection, day: date) -> dict[str, Any] | None:
    """This day's awake-quiet series [(epoch, RMSSD)] and their own baseline (median and robust sd of the daily quiet
    ln RMSSD of the BASELINE_DAYS before); None when either is missing."""
    try:
        samples = [(r[0], r[1]) for r in connection.execute(
            "SELECT start, rmssd FROM derived_heartbeat_series WHERE date_local=? AND context='awake_quiet' AND used=1 AND rmssd>0"
            " ORDER BY start", (day.isoformat(),)).fetchall()]
        history = [r[0] for r in connection.execute(
            "SELECT quiet_ln_rmssd FROM derived_hrv_beats_daily WHERE quiet_ln_rmssd IS NOT NULL AND date_local BETWEEN ? AND ?",
            ((day - timedelta(days=BASELINE_DAYS)).isoformat(), (day - timedelta(days=1)).isoformat())).fetchall()]
    except sqlite3.OperationalError:
        return None
    if not samples or len(history) < MIN_DAYTIME_BASELINE:
        return None
    middle = median(history)
    return {"samples": samples, "ln_median": middle, "days": len(history),
            "ln_sd": max(1.4826 * median(abs(v - middle) for v in history), MAD_FLOOR_LN)}


def _pearson(pairs: list[tuple[float, float]]) -> float | None:
    if len(pairs) < 3:
        return None
    mx, my = fmean(a for a, _ in pairs), fmean(b for _, b in pairs)
    sx, sy = math.sqrt(sum((a - mx) ** 2 for a, _ in pairs)), math.sqrt(sum((b - my) ** 2 for _, b in pairs))
    return None if not sx or not sy else round(sum((a - mx) * (b - my) for a, b in pairs) / sx / sy, 4)


def _nearest_sdnn(apple: list[tuple[float, float]], start: float) -> float | None:
    # Bisect the signed offsets to use the exact same inclusive floating-point
    # boundary as the old full scan. Keep its (distance, value) tie-break.
    def offset(sample):
        return sample[0] - start

    lo = bisect_left(apple, -60, key=offset)
    hi = bisect_right(apple, 60, key=offset)
    if lo == hi:
        return None
    return min((abs(offset(sample)), sample[1]) for sample in apple[lo:hi])[1]


def agreement(connection: sqlite3.Connection, days: int = 90, now: datetime | None = None) -> dict[str, Any]:
    """Our SDNN of each used series against Apple's SDNN sample recorded over it (start within 60 s), and ln RMSSD
    against ln SDNN. The check that the series are parsed correctly."""
    now = now or datetime.now(timezone.utc)
    since = now.timestamp() - days * 86400
    try:
        mine = [tuple(r) for r in connection.execute(
            "SELECT start, sdnn, ln_rmssd, date_local FROM derived_heartbeat_series WHERE used=1 AND start>=?", (since,))]
    except sqlite3.OperationalError:
        mine = []
    apple = sorted((p[0]["start"], p[0]["value"]) for _, p in _bodies(connection, SDNN_TYPE, since - 86400)
                   if isinstance(p[0].get("start"), (int, float)) and isinstance(p[0].get("value"), (int, float))) if mine else []
    pairs = []
    for start, sdnn, _, _ in mine:
        matched = _nearest_sdnn(apple, start)
        if matched is not None:
            pairs.append((sdnn, matched))
    covered = len({r[3] for r in mine})
    gap = [abs(a - b) for a, b in pairs]
    return {"days_with_series": covered, "days_needed": AGREEMENT_DAYS, "ready": covered >= AGREEMENT_DAYS, "series": len(mine),
            "matched_apple": len(pairs), "r_sdnn_apple": _pearson(pairs),
            "median_abs_diff_ms": round(median(gap), 2) if gap else None,
            "r_ln_rmssd_ln_sdnn": _pearson([(r[2], math.log(r[1])) for r in mine if r[2] is not None and r[1] and r[1] > 0])}


def summary(connection: sqlite3.Connection, days: int = 30, today: date | None = None) -> dict[str, Any]:
    today = today or datetime.now(ZoneInfo(TZ)).date()
    try:
        cursor = connection.execute("SELECT date_local, night_series, night_ln_rmssd, night_rmssd, night_sdnn, quiet_series,"
                                    " quiet_ln_rmssd, series, rejected FROM derived_hrv_beats_daily WHERE date_local>=?"
                                    " ORDER BY date_local", ((today - timedelta(days=days - 1)).isoformat(),))
        names = [c[0] for c in cursor.description]
        items = [dict(zip(names, tuple(r))) for r in cursor.fetchall()]
    except sqlite3.OperationalError:
        items = []
    return {"algorithm": ALGORITHM, "evidence_level": EVIDENCE, "status": "ok" if items else "no_series",
            "min_night_series": MIN_NIGHT_SERIES, "used_by_scores": True, "items": items,
            "agreement": agreement(connection),
            "note": "由手表记录的逐拍心跳自己计算。恢复分和预警优先用夜间值，压力优先用清醒安静时段的值；各自和自己的基线比，数据不够时改用 Apple 的 SDNN。"}

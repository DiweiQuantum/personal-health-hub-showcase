"""P1: custom energy estimate. Reads never recompute."""
from __future__ import annotations

import json
import math
import sqlite3
from bisect import bisect_left
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from statistics import fmean
from typing import Any, Iterator, NamedTuple, Protocol
from zoneinfo import ZoneInfo

from fastapi import FastAPI, HTTPException, Query

from . import energy_model, hrv_beats
from . import tension as tension_model
from .hk_workouts import extra_trimp, healthkit_extra_sessions
from .l2 import SLEEP_ASLEEP, healthkit_window_bodies, source_rank
from .scores import read_score_rows

ALGORITHM_VERSION = "custom-energy-v5"       # v5: 5-minute steps and 5-minute pressure slots (model: energy_model.py)
EVIDENCE_LEVEL = "custom_unvalidated"
DEFAULT_TZ = "Asia/Hong_Kong"
MIN_VALUE, MAX_VALUE = 5.0, 100.0
SIGNALS = {
    "HKQuantityTypeIdentifierHeartRate": "hr",
    "HKQuantityTypeIdentifierHeartRateVariabilitySDNN": "hrv",
    "HKQuantityTypeIdentifierStepCount": "steps",
    "HKQuantityTypeIdentifierActiveEnergyBurned": "active_energy",
    "HKCategoryTypeIdentifierSleepAnalysis": "sleep",
}
HK_HR, HK_HRV, HK_STEPS, HK_ENERGY, HK_SLEEP = SIGNALS
# Predates the audit: 50% of HR bins (and at least 24 quarter-hour or 12 hour bins).
# Even below the hourly threshold, retain isolated observed hourly bins and flag sparsity.
DENSITY_THRESHOLD = 0.50
MIN_QUARTER_SLOTS, MIN_HOUR_SLOTS = 24, 12
PARAMETERS = {
    "wake_recovery_weight": 0.55,
    "wake_duration_weight": 0.25,
    "wake_efficiency_weight": 0.20,
    "wake_target_sleep_hours": 8.0,
    # what each stretch of time adds or takes is configured in energy_model.MODEL
    "baseline_max_age_days": 28,
}
DDL = """
CREATE TABLE IF NOT EXISTS derived_daily_energy(
  date_local TEXT NOT NULL, timezone TEXT NOT NULL, algorithm_version TEXT NOT NULL,
  payload_json TEXT NOT NULL, evidence_level TEXT NOT NULL, computed_at TEXT NOT NULL,
  PRIMARY KEY(date_local, timezone, algorithm_version)
)
"""


class EnergyReader(Protocol):
    def execute(self, sql: str, parameters: tuple = (), /) -> sqlite3.Cursor: ...


def ensure_energy_schema(connection: sqlite3.Connection) -> None:
    connection.execute(DDL)


def _span(day: date, tz_name: str) -> tuple[float, float]:
    zone = ZoneInfo(tz_name)
    tomorrow = day + timedelta(days=1)
    return (datetime.combine(day, datetime.min.time(), zone).timestamp(),
            datetime.combine(tomorrow, datetime.min.time(), zone).timestamp())


def _epoch(value: Any) -> float | None:
    if isinstance(value, str):
        try:
            parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
            value = parsed.timestamp() if parsed.tzinfo is not None else None
        except (ValueError, OverflowError):
            return None
    value = _number(value)
    return value if value is not None and -62135510400 < value < 253402214400 else None


def _number(value: Any) -> float | None:
    return float(value) if isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value) else None


def _points(body: dict) -> list[tuple[float, float]]:
    start = _epoch(body.get("start"))
    value = _number(body.get("value"))
    if start is not None and value is not None:
        return [(start, value)]
    offset = body.get("pointTimeBasis") == "secondsSinceSampleStart"
    result = []
    for point in body.get("points") or []:
        t = _epoch(point.get("time"))
        if offset:
            t = _epoch(start + t) if start is not None and t is not None else None
        value = _number(point.get("value"))
        if not point.get("gap") and t is not None and value is not None:
            result.append((t, value))
    return result


@dataclass
class RawDay:
    points: dict[str, list[tuple[float, float]]] = field(default_factory=lambda: defaultdict(list))
    sleep: list[tuple[float, float, int, str]] = field(default_factory=list)
    sourced: dict[str, list[tuple[float, float, str]]] = field(default_factory=lambda: defaultdict(list))


class Workout(NamedTuple):
    start: float
    end: float
    trimp: float | None
    sport: str


def _raw_days(connection: sqlite3.Connection, first: date, last: date, tz_name: str) -> dict[date, RawDay]:
    zone = ZoneInfo(tz_name)
    result = defaultdict(RawDay)
    lo, hi = _span(first, tz_name)[0], _span(last, tz_name)[1]
    # Raw quantity/category samples are scalar part-0 bodies in the HealthKit protocol.
    # The shared reader enforces newest complete, non-tombstoned typed identities.
    # two days of margin: a sample may start before the day it reaches into (sleep, series)
    for typ, body in healthkit_window_bodies(connection, list(SIGNALS), lo - 2 * 86400, hi):
        key = SIGNALS[typ]
        if key == "sleep":
            a, b, category = _epoch(body.get("start")), _epoch(body.get("end")), body.get("categoryValue")
            if a is None or b is None or not a < b or b <= lo or a >= hi or type(category) is not int or category not in range(6):
                continue
            source = (body.get("source") or {}).get("bundle") or "unknown"
            d = datetime.fromtimestamp(max(a, lo), zone).date()
            while d <= last and _span(d, tz_name)[0] < b:
                result[d].sleep.append((a, b, category, source))
                d += timedelta(days=1)
            continue
        bundle = (body.get("source") or {}).get("bundle") or "unknown"
        for t, value in _points(body):
            if not lo <= t < hi or (not 25 <= value <= 230 if key == "hr" else value < 0):
                continue
            day = datetime.fromtimestamp(t, zone).date()
            result[day].points[key].append((t, value))
            if key in ("steps", "active_energy"):
                result[day].sourced[key].append((t, value, bundle))
    return result


def _edges(lo: float, hi: float, seconds: int) -> list[float]:
    return [float(t) for t in range(int(lo), int(hi), seconds)] + [hi]


def _longest_empty(slots: set[int], n: int) -> int:
    return max(b - a - 1 for a, b in zip([-1, *sorted(slots)], [*sorted(slots), n]))


def _covered_bins(points: list, intervals: list, edges: list[float]) -> dict:
    step = edges[1] - edges[0]
    slots = {int((t - edges[0]) // step) for t, _ in points}
    if intervals:
        slots.update(i for i, (a, b) in enumerate(zip(edges, edges[1:])) if any(x < b and y > a for x, y in intervals))
    n = len(edges) - 1
    return {"observed": len(slots), "total": n, "ratio": round(len(slots) / n, 4), "longest_empty_bins": _longest_empty(slots, n)}


def _density(raw: RawDay, day: date, tz_name: str) -> dict[str, Any]:
    lo, hi = _span(day, tz_name)
    quarter, hour = _edges(lo, hi, 900), _edges(lo, hi, 3600)
    signals = {}
    for key in SIGNALS.values():
        points = raw.points.get(key, [])
        intervals = [(a, b) for a, b, _, _ in raw.sleep] if key == "sleep" else []
        signals[key] = {
            "samples": len(points) + len(intervals), "kind": "category_interval" if key == "sleep" else "point",
            "quarter": _covered_bins(points, intervals, quarter), "hour": _covered_bins(points, intervals, hour),
        }
    def supported(bins: dict, minimum: int) -> bool:
        return bins["observed"] >= minimum and bins["observed"] / bins["total"] >= DENSITY_THRESHOLD
    quarter_ok = supported(signals["hr"]["quarter"], MIN_QUARTER_SLOTS)
    hourly_ok = supported(signals["hr"]["hour"], MIN_HOUR_SLOTS)
    return {"date": day.isoformat(), "signals": signals, "selected_step_min": 15 if quarter_ok else 60,
            "hourly_supported": hourly_ok}


def density_report(connection: sqlite3.Connection, day: date, tz_name: str = DEFAULT_TZ) -> dict[str, Any]:
    return _density(_raw_days(connection, day, day, tz_name)[day], day, tz_name)


def _tables(connection: EnergyReader) -> set[str]:
    return {r[0] for r in connection.execute("SELECT name FROM sqlite_master WHERE type IN ('table','view')")}


def _verified_resting_baseline(connection: sqlite3.Connection, day: date) -> float | None:
    if "derived_daily_baseline" not in _tables(connection):
        return None
    earliest = day - timedelta(days=PARAMETERS["baseline_max_age_days"])
    row = connection.execute(
        "SELECT baseline_median_ln FROM derived_daily_baseline WHERE metric='restingHR' "
        "AND source_system='healthkit_apple' AND date_local BETWEEN ? AND ? "
        "AND baseline_median_ln IS NOT NULL ORDER BY date_local DESC LIMIT 1",
        (earliest.isoformat(), day.isoformat()),
    ).fetchone()
    ln = _number(row[0]) if row else None
    return math.exp(ln) if ln is not None and math.log(25) <= ln <= math.log(230) else None


def _daily_health(connection: sqlite3.Connection, day: date) -> dict:
    columns = {r[1] for r in connection.execute("PRAGMA table_info(derived_daily_health)")}
    wanted = [c for c in ("sleep_s", "sleep_efficiency", "sleep_offset_min", "sources_json") if c in columns]
    if not wanted:
        return {}
    row = connection.execute(f"SELECT {','.join(wanted)} FROM derived_daily_health WHERE date_local=?", (day.isoformat(),)).fetchone()
    return dict(zip(wanted, row)) if row else {}


def _wake_value(health: dict, recovery: float | None) -> tuple[float | None, list[str]]:
    seconds, efficiency = _number(health.get("sleep_s")), _number(health.get("sleep_efficiency"))
    duration_score = min(100, seconds / (3600 * PARAMETERS["wake_target_sleep_hours"]) * 100) if seconds and seconds > 0 else None
    efficiency_score = efficiency * 100 if efficiency is not None and 0 <= efficiency <= 1 else None
    inputs = (("recovery", recovery, "wake_recovery_weight"), ("sleep_duration", duration_score, "wake_duration_weight"),
              ("sleep_efficiency", efficiency_score, "wake_efficiency_weight"))
    observed = [(max(0, min(100, v)), PARAMETERS[k]) for _, v, k in inputs if v is not None]
    missing = [name for name, v, _ in inputs if v is None]
    return (round(_clip(sum(v * w for v, w in observed) / sum(w for _, w in observed)), 2) if observed else None), missing


def _workouts(connection: sqlite3.Connection, last: date, tz_name: str) -> list[Workout]:
    tables = _tables(connection)
    sessions = []
    workouts = []
    if "derived_session_features" in tables:
        for d, start, duration, trimp, sport in connection.execute(
                "SELECT date_local,start_time_utc,duration_s,trimp_banister,sport FROM derived_session_features"):
            a, length = _epoch(start), _number(duration)
            if length is not None and length > 0:
                sessions.append({"date_local": d, "start_time_utc": start, "duration_s": length})
                if a is not None:
                    workouts.append(Workout(a, a + length, _nonnegative(trimp), str(sport or "other")))
    if "derived_runs" in tables and "derived_session_features" in tables:
        row = connection.execute("SELECT params_json FROM derived_runs WHERE job='hubanalytics' ORDER BY id DESC LIMIT 1").fetchone()
        if row:
            params = json.loads(row[0]).get("load") or {}
            for workout in healthkit_extra_sessions(connection, sessions, last + timedelta(days=1), tz_name):
                a = _epoch(workout["start_time_utc"])
                if a is not None:
                    workouts.append(Workout(a, a + workout["duration_s"], _nonnegative(extra_trimp(workout, params)), "other"))
    return sorted(workouts, key=lambda w: (w[0], w[1]))


def _nonnegative(value: Any) -> float | None:
    valid = _number(value)
    return valid if valid is not None and valid >= 0 else None


def _union(intervals: list[tuple[float, float]]) -> list[tuple[float, float]]:
    merged: list[tuple[float, float]] = []
    for a, b in sorted(intervals):
        if merged and a <= merged[-1][1]:
            merged[-1] = (merged[-1][0], max(b, merged[-1][1]))
        else:
            merged.append((a, b))
    return merged


def _subtract(intervals: list[tuple[float, float]], blocked: list[tuple[float, float]]) -> list[tuple[float, float]]:
    for x, y in blocked:
        intervals = [(lo, hi) for a, b in intervals for lo, hi in ((a, min(b, x)), (max(a, y), b)) if lo < hi]
    return intervals


def _asleep(raw: RawDay, health: dict, lo: float) -> list[tuple[float, float]]:
    # Prefer the daily sleep source per night, never stack overlapping providers/stages.
    source = json.loads(health.get("sources_json") or "{}").get("sleep_s", "").removeprefix("healthkit:")
    groups = defaultdict(list)
    for a, b, category, bundle in raw.sleep:
        if category in SLEEP_ASLEEP:
            # Split groups at noon; evening sleep must not pick the morning provider by accident.
            groups[b > lo + 12 * 3600].append((a, b, category, bundle))
    out = []
    for evening, records in groups.items():
        ranked = {bundle: (not evening and bundle == source, any(c in (3, 4, 5) for _, _, c, s in records if s == bundle),
                           -source_rank(bundle), bundle) for _, _, _, bundle in records}
        winner = max(ranked, key=ranked.__getitem__)
        out.extend((a, b) for a, b, _, bundle in records if bundle == winner)
    return _union(out)


def _iso(t: float) -> str:
    return datetime.fromtimestamp(t, timezone.utc).isoformat()


def _clip(x: float) -> float:
    return max(MIN_VALUE, min(MAX_VALUE, x))


def tension_loads(slot: dict) -> tuple[float, float]:
    """(drain, rest recharge) of one tension slot, in energy points."""
    if slot["state"] != "quiet" or slot.get("delta") is None:
        return 0.0, 0.0
    return energy_model.quiet_loads(slot["delta"], slot.get("hrv_z"), tension_model.SLOT_S)


def _load_limits(connection: sqlite3.Connection) -> tuple[float | None, float | None]:
    """(resting, maximum) heart rate the training load was computed with."""
    if "derived_runs" not in _tables(connection):
        return None, None
    row = connection.execute("SELECT params_json FROM derived_runs WHERE job='hubanalytics' ORDER BY id DESC LIMIT 1").fetchone()
    params = (json.loads(row[0]).get("load") or {}) if row else {}
    return _number(params.get("hr_rest")), _number(params.get("hr_max"))


def workout_fatigue(workouts: list[Workout], raw: dict, limits: tuple) -> dict[Workout, energy_model.Fatigue]:
    """Cumulative load of every workout, from the heart rate of the loaded days when there is enough of it."""
    heart = sorted(point for day in raw.values() for point in day.points.get("hr", []))
    out = {}
    for w in workouts:
        samples = heart[bisect_left(heart, (w.start,)):bisect_left(heart, (w.end,))]
        item = energy_model.fatigue(w.start, w.end, samples, *limits, w.trimp)
        if item is not None:
            out[w] = item
    return out


def drain_note(series: list[dict], tz_name: str) -> str | None:
    """One sentence about the longest stretch of moderate-or-higher tension, when it cost enough."""
    zone = ZoneInfo(tz_name)
    runs, current = [], []
    for slot in series:
        if slot.get("band") in ("moderate", "high"):
            current.append(slot)
        elif current:
            runs.append(current)
            current = []
    if current:
        runs.append(current)
    scored = [(sum(tension_loads({**s, "state": "quiet"})[0] for s in run), run) for run in runs]
    if not scored:
        return None
    cost, run = max(scored, key=lambda x: x[0])
    if cost < DRAIN_NOTE_MIN_COST:
        return None
    first = datetime.fromisoformat(run[0]["time"]).astimezone(zone)
    last = datetime.fromisoformat(run[-1]["time"]).astimezone(zone) + timedelta(seconds=tension_model.SLOT_S)
    level = "高" if sum(s["band"] == "high" for s in run) * 2 > len(run) else "中度"
    return f"{first:%H:%M}–{last:%H:%M} 持续{level}{tension_model.display_name().removesuffix('度')}，额外消耗 {cost:.0f}"


DRAIN_NOTE_MIN_COST = 5.0


def _build(connection: sqlite3.Connection, day: date, tz_name: str, raw: RawDay,
           workouts: list[Workout], score_rows: dict, now: float | None = None,
           tired: dict | None = None) -> dict[str, Any]:
    density = _density(raw, day, tz_name)
    health = _daily_health(connection, day)
    recovery = _number(score_rows.get((day.isoformat(), "recovery")))
    wake, missing = _wake_value(health, recovery)
    wake_missing = missing.copy()
    lo, hi = _span(day, tz_name)
    # dense days are drawn in 5-minute steps; a sparse day keeps hourly ones
    step = tension_model.SLOT_S // 60 if density["selected_step_min"] == 15 else density["selected_step_min"]
    edges = _edges(lo, hi, step * 60)
    baseline = _verified_resting_baseline(connection, day)
    heart = sorted(raw.points.get("hr", []))
    recovering = tension_model.recovery_windows(workouts, lo, hi)      # includes last evening's workout
    tired = tired or {}
    # fatigue that still falls back during this day, last evening's included
    carried = [(w, f) for w, f in sorted(tired.items()) if w.start < hi and w.end + 6 * energy_model.MODEL["epoc_tau_min"] * 60 > lo]
    workouts = [w for w in workouts if w.start < hi and w.end > lo]
    exercise_clock = _union([(w.start, w.end) for w in workouts])
    source_sleep = _asleep(raw, health, lo)
    asleep = _subtract(source_sleep, exercise_clock)
    not_quiet = asleep + exercise_clock
    if baseline is None:
        missing.append("verified_resting_hr_baseline")
    if not heart:
        missing.append("heart_rate_missing")
    if not density["hourly_supported"]:
        missing.append("heart_rate_sparse")
    if not asleep:
        missing.append("observed_sleep_intervals")
    if any(w not in tired for w in workouts):
        missing.append("workout_trimp_missing")
    if "derived_session_features" not in _tables(connection):
        missing.append("workout_source_missing")
    if "derived_daily_load" in _tables(connection):
        row = connection.execute("SELECT trimp FROM derived_daily_load WHERE date_local=?", (day.isoformat(),)).fetchone()
        timed_trimp = sum(w.trimp for w in workouts if lo <= w.start < hi and w.trimp is not None)
        if row and row[0] is not None and row[0] > timed_trimp + .05:
            missing.append("daily_trimp_not_fully_timed")
    offset = _number(health.get("sleep_offset_min"))
    wake_at = lo + offset * 60 if offset is not None and 0 <= offset * 60 < hi - lo else None
    if wake_at is None:
        morning = [(a, b) for a, b in asleep if a < lo + 6 * 3600 and lo < b <= lo + 13 * 3600]
        if morning:
            wake_at = max(morning, key=lambda ab: ab[1] - ab[0])[1]
        else:
            missing.append("wake_time_missing")
    base, variability, source = tension_model.baselines(connection, day), raw.points.get("hrv", []), "apple_sdnn"
    own = hrv_beats.daytime(connection, day)
    if own:                              # our awake-quiet RMSSD against its own baseline; never mixed with SDNN
        base, variability, source = {**base, "ln_sdnn": own["ln_median"], "ln_sdnn_sd": own["ln_sd"], "hrv_n": own["days"]}, own["samples"], "heartbeat_rmssd"
    tense = tension_model.compute(
        lo, hi, heart=heart, hrv=variability, steps=raw.sourced.get("steps", []),
        energy=raw.sourced.get("active_energy", []), sleep=asleep, workouts=exercise_clock,
        base=base, now=now, recovery=recovering)
    tense["baseline"]["hrv_source"] = source
    if tense["status"] == "insufficient_baseline":
        missing.append("tension_baseline_missing")
    tense_slots = [(_epoch(s["time"]), s) for s in tense["series"]]
    efficiency = _number(health.get("sleep_efficiency"))
    resting = tense["baseline"]["resting_hr"]

    def charged(a: float, b: float) -> float:
        return energy_model.sleep_charge(a, b, heart, resting, efficiency)

    # For observed pre-wake sleep reconstruct only its charge, anchored at the wake estimate.
    # No backwards awake estimates; the first post-wake observation starts at the same anchor.
    before_wake = [(max(a, lo), min(b, wake_at)) for a, b in asleep if min(b, wake_at) > max(a, lo)] if wake_at is not None else []
    overnight = sum(charged(a, b) for a, b in before_wake)
    before = _clip(wake - overnight) if wake is not None else None
    sleep_missing = not asleep or efficiency is None
    event_loss: dict[Workout, float] = defaultdict(float)
    unpaid: dict[Workout, float] = defaultdict(float)          # recovery cost of bins without any observation
    series = []
    depletion = {"exercise": 0.0, "stress": 0.0}
    recharge = {"rest": 0.0, "sleep": 0.0}
    clipping = 0.0
    wake_adjustment = 0.0
    last_evidence = None
    hr_index = 0
    anchored = wake_at is None
    if wake is not None and before is not None:
        previous = before
        for a, b in zip(edges, edges[1:]):
            # tension slots belong to the energy bin they start in; nothing before the wake anchor counts
            quiet = [(t, s) for t, s in tense_slots if a <= t < b and s["state"] == "quiet"
                     and (wake_at is None or t >= wake_at)]
            hr = []
            while hr_index < len(heart) and heart[hr_index][0] < b:
                t, value = heart[hr_index]
                hr_index += 1
                if (wake_at is None or t >= wake_at) and not any(x <= t < y for x, y in not_quiet):
                    hr.append((t, value))
            sleep_parts = [(max(a, x), min(b, y)) for x, y in asleep if x < b and y > a]
            if wake_at is not None and not anchored and a <= wake_at < b:
                charge_before = sum(charged(x, min(y, wake_at)) for x, y in sleep_parts if x < wake_at)
                recharge["sleep"] += charge_before
                prewake = previous + charge_before
                clipping += _clip(prewake) - prewake
                wake_adjustment += wake - _clip(prewake)
                previous, anchored = wake, True
                sleep_parts = [(max(x, wake_at), y) for x, y in sleep_parts if y > wake_at]
                wake_evidence = [wake_at] if overnight else []
            else:
                wake_evidence = []
            exercise_parts = [(w, max(a, w.start), min(b, w.end)) for w in workouts
                              if w.start < b and w.end > a and w in tired]
            for w, item in carried:                       # nothing before the wake anchor is charged
                cost = energy_model.exercise_cost(item, max(a, wake_at or a), b) if b > (wake_at or a) else 0.0
                if cost > 0:
                    unpaid[w] += cost
            evidence = wake_evidence + [y for _, y in sleep_parts] + [t for t, _ in hr]
            evidence += [y for _, _, y in exercise_parts]
            if not evidence:
                continue
            gross = sum(unpaid.values())
            exercise = min(energy_model.MODEL["exercise_cap_per_hour"] * (b - a) / 3600, gross)
            loads = [tension_loads(s) for _, s in quiet]
            stress, rest = sum(x for x, _ in loads), sum(y for _, y in loads)
            charge = sum(charged(x, y) for x, y in sleep_parts)
            proposed = previous + charge + rest - exercise - stress
            value = _clip(proposed)
            clipping += value - proposed
            previous = value
            depletion["exercise"] += exercise
            depletion["stress"] += stress
            recharge["rest"] += rest
            recharge["sleep"] += charge
            if exercise > 0:
                for w, cost in unpaid.items():
                    event_loss[w] += cost * exercise / gross
            unpaid.clear()
            # The integration uses clipped bins; freshness uses source timestamps,
            # not a bin edge or a derived wake clock.
            observed = [y for x, y in source_sleep if any(x < end and y > start for start, end in sleep_parts)
                        or (wake_evidence and wake_at is not None and x < wake_at and y > lo)]
            observed += [w.end for w, _, _ in exercise_parts]
            observed += [t for t, _ in hr]
            if observed:
                latest = max(observed)
                last_evidence = latest if last_evidence is None else max(last_evidence, latest)
            series.append({"time": _iso(a), "value": round(value, 2)})
    if sleep_missing:
        missing.append("sleep_recharge_quality_incomplete")
    if not series:
        missing.append("no_usable_series")
    events = [{"slot": int((max(lo, w.start) - lo) // (60 * step)), "time": _iso(max(lo, w.start)),
               "kind": "exercise", "sport": w.sport, "delta": round(-event_loss[w], 2),
               "load": round(tired[w].total, 1), "load_basis": tired[w].basis}
              for w, _ in carried if event_loss.get(w, 0) >= .005]
    observed, total = len(series), len(edges) - 1
    return {"date_local": day.isoformat(), "timezone": tz_name, "step_min": step, "series": series,
            "wake_value": wake, "wake_at": None if wake_at is None or wake is None else _iso(wake_at),
            "wake_missing": wake_missing, "initial_value": before if series else None,
            "current_value": series[-1]["value"] if series else None,
            "as_of": _iso(last_evidence) if last_evidence is not None else None,
            "depletion": {k: round(v, 2) for k, v in depletion.items()},
            "recharge": {k: round(v, 2) for k, v in recharge.items()}, "clipping_adjustment": round(clipping, 2),
            "wake_anchor_adjustment": round(wake_adjustment, 2),
            "breakdown": {"sleep": round(recharge["sleep"], 2), "exercise": round(-depletion["exercise"], 2),
                          "tension": round(-depletion["stress"], 2), "rest": round(recharge["rest"], 2),
                          "clipping": round(clipping, 2), "wake_anchor": round(wake_adjustment, 2)},
            "drain_note": drain_note(tense["series"], tz_name), "tension": tense,
            "events": events, "coverage": {"step_min": step, "slots": total, "observed_slots": observed,
                                              "ratio": round(observed / total, 4), "raw_density": density["signals"]},
            "missing_reasons": sorted(set(missing)), "algorithm_version": ALGORITHM_VERSION, "evidence_level": EVIDENCE_LEVEL,
            "model": energy_model.NAME}


def build_days(connection: sqlite3.Connection, start: date, end: date, tz_name: str = DEFAULT_TZ, *,
               score_connection: sqlite3.Connection | None = None) -> Iterator[dict[str, Any]]:
    if end < start:
        raise ValueError("end_before_start")
    raw = _raw_days(connection, start - timedelta(days=1), end, tz_name)      # a day earlier for last evening's workout
    workouts = _workouts(connection, end, tz_name)
    since = _span(start - timedelta(days=1), tz_name)[0]
    tired = workout_fatigue([w for w in workouts if w.end > since], raw, _load_limits(connection))
    scores = {(r[0], r[1]): r[2] for r in read_score_rows(score_connection if score_connection is not None else connection,
                                                          start.isoformat(), end.isoformat())}
    for i in range((end - start).days + 1):
        day = start + timedelta(days=i)
        _, day_end = _span(day, tz_name)
        yield _build(connection, day, tz_name, raw.pop(day, RawDay()), workouts, scores,
                     now=min(day_end, datetime.now(timezone.utc).timestamp()), tired=tired)


def build_day(connection: sqlite3.Connection, day: date, tz_name: str = DEFAULT_TZ) -> dict[str, Any]:
    return next(build_days(connection, day, day, tz_name))


def recompute_energy(connection: sqlite3.Connection, start: date, end: date, tz_name: str = DEFAULT_TZ) -> dict[str, Any]:
    computed_at = datetime.now(timezone.utc).isoformat()
    with connection:
        ensure_energy_schema(connection)
        for payload in build_days(connection, start, end, tz_name):
            connection.execute("INSERT OR REPLACE INTO derived_daily_energy VALUES (?,?,?,?,?,?)",
                               (payload["date_local"], tz_name, ALGORITHM_VERSION, json.dumps(payload, sort_keys=True, allow_nan=False),
                                EVIDENCE_LEVEL, computed_at))
    return {"days": (end - start).days + 1, "algorithm_version": ALGORITHM_VERSION, "evidence_level": EVIDENCE_LEVEL}


def read_energy(connection: EnergyReader, day: date, tz_name: str = DEFAULT_TZ) -> dict[str, Any]:
    if "derived_daily_energy" in _tables(connection):
        row = connection.execute("SELECT payload_json FROM derived_daily_energy WHERE date_local=? AND timezone=? AND algorithm_version=?",
                                 (day.isoformat(), tz_name, ALGORITHM_VERSION)).fetchone()
        if row:
            payload = json.loads(row[0])
            payload.setdefault("revision", None)
            payload["tension_name"] = tension_model.display_name()
            return payload
    lo, hi = _span(day, tz_name)
    return {"date_local": day.isoformat(), "timezone": tz_name, "step_min": 60, "series": [], "wake_value": None,
            "wake_at": None, "wake_missing": ["not_computed"], "initial_value": None, "current_value": None,
            "as_of": None, "depletion": {"exercise": 0.0, "stress": 0.0}, "recharge": {"rest": 0.0, "sleep": 0.0},
            "clipping_adjustment": 0.0, "wake_anchor_adjustment": 0.0, "events": [], "coverage": {"step_min": 60, "slots": len(_edges(lo, hi, 3600)) - 1,
                                                                      "observed_slots": 0, "ratio": 0.0, "raw_density": {}},
            "missing_reasons": ["energy_not_computed"], "revision": None, "tension_name": tension_model.display_name(),
            "algorithm_version": ALGORITHM_VERSION, "evidence_level": EVIDENCE_LEVEL}


def read_tension(connection: EnergyReader, day: date, tz_name: str = DEFAULT_TZ) -> dict[str, Any]:
    stored = read_energy(connection, day, tz_name).get("tension")
    empty = tension_model.summarise([], {}, None)
    payload = stored or {**empty, "status": "not_computed"}
    return {"date_local": day.isoformat(), **tension_model.refresh_staleness(payload, datetime.now(timezone.utc).timestamp())}


def register_energy_routes(app: FastAPI, connection: EnergyReader, read_auth: list) -> None:
    @app.get("/api/analytics/tension", dependencies=read_auth)
    def tension(date_str: str = Query(..., alias="date", pattern=r"^[0-9]{4}-[0-9]{2}-[0-9]{2}$")) -> dict[str, Any]:
        try:
            parsed = date.fromisoformat(date_str)
            if parsed in (date.min, date.max):
                raise ValueError
        except ValueError:
            raise HTTPException(status_code=422, detail="invalid_date") from None
        return read_tension(connection, parsed)

    @app.get("/api/analytics/energy", dependencies=read_auth)
    def energy(date_str: str = Query(..., alias="date", pattern=r"^[0-9]{4}-[0-9]{2}-[0-9]{2}$")) -> dict[str, Any]:
        try:
            parsed = date.fromisoformat(date_str)
            if parsed in (date.min, date.max):
                raise ValueError
        except ValueError:
            raise HTTPException(status_code=422, detail="invalid_date") from None
        return read_energy(connection, parsed)

    @app.get("/api/analytics/energy/sync", dependencies=read_auth)
    def energy_sync(date_str: str = Query(..., alias="date", pattern=r"^[0-9]{4}-[0-9]{2}-[0-9]{2}$")) -> dict[str, Any]:
        try:
            parsed = date.fromisoformat(date_str)
            if parsed in (date.min, date.max):
                raise ValueError
        except ValueError:
            raise HTTPException(status_code=422, detail="invalid_date") from None
        from .energy_refresh import sync_status
        return sync_status(connection, parsed)

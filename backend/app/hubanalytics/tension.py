"""Daytime body tension (shown to the user as "压力"), custom_unvalidated. It describes how worked-up the body looks while sitting
still; caffeine, heat or excitement raise it too. It is not psychological stress and not a diagnosis.

5-minute slots of the local day (v3; 15 before), first match wins:
  sleep      at least half the slot inside the night's sleep intervals
  exercise   overlaps a recorded workout
  recovery   at least half the slot within RECOVERY_MIN after a workout, RECOVERY_LONG_MIN after one whose TRIMP is
             above the RECOVERY_PERCENTILE of the person's workouts of the previous RECOVERY_HISTORY_DAYS days
             (heart rate is still coming down; not scored, and the workout's own energy cost already covers it)
  active     steps or active energy within the QUIET_WINDOW_S around the slot above the QUIET limits (not scored)
  quiet      heart-rate samples present: scored
  no_data    otherwise
Score (quiet slots only)
  delta = mean heart rate of the slot - personal resting baseline (median Apple resting HR of the previous
          BASELINE_DAYS days, at least MIN_BASELINE values)
  base  = (delta - DELTA_ZERO) / (DELTA_FULL - DELTA_ZERO) x 100, clipped to 0..100
  HRV correction when an SDNN sample lies within HRV_WINDOW_S of the slot: z of ln(SDNN) against the personal
          median / robust sd of the same days, clipped to +-3; score = base - HRV_POINTS_PER_Z x z
The score is continuous 0..100 and shown as such; BANDS only feed the sleep advice and the weekly text.
All figures are configured here and are chosen, not validated.
"""
from __future__ import annotations

import json
import math
import os
import sqlite3
from datetime import date, datetime, timedelta, timezone
from statistics import fmean, median
from typing import Any, Iterable

from .core import percentile

ALGORITHM = "body-tension-v3"
EVIDENCE = "custom_unvalidated"
DEFAULT_NAME = "压力"
SLOT_S = 300
QUIET_WINDOW_S = 900              # movement is judged over this window centred on the slot
QUIET_MAX_STEPS = 60.0            # within the window
QUIET_MAX_ACTIVE_KCAL = 15.0      # within the window
RECOVERY_MIN, RECOVERY_LONG_MIN = 120, 180
RECOVERY_PERCENTILE = 0.90
RECOVERY_HISTORY_DAYS, RECOVERY_MIN_SESSIONS = 180, 10      # fewer earlier workouts: always RECOVERY_MIN
DELTA_ZERO, DELTA_FULL = 5.0, 35.0
HRV_WINDOW_S = 1800
HRV_POINTS_PER_Z = 6.0
HRV_MAD_FLOOR = 0.05
BASELINE_DAYS, MIN_BASELINE = 28, 7
STALE_MINUTES = 180
BANDS = ((25.0, "relaxed", "放松"), (50.0, "light", "轻度"), (75.0, "moderate", "中度"), (100.0, "high", "高"))
NOTE = "反映身体紧绷状态，咖啡、天热、兴奋也会让它升高，不等于心理压力，也不是诊断。"


def display_name() -> str:
    return os.environ.get("PERSONAL_HEALTH_HUB_TENSION_NAME", "").strip()[:12] or DEFAULT_NAME


def band(score: float) -> tuple[str, str]:
    for upper, key, label in BANDS:
        if round(score) <= upper:
            return key, label
    return BANDS[-1][1], BANDS[-1][2]


def baselines(connection: sqlite3.Connection, day: date) -> dict[str, Any]:
    """Resting-HR median and ln(SDNN) median / robust sd from the Apple values of the days before `day`."""
    try:
        rows = connection.execute(
            "SELECT resting_hr, hrv_sdnn_ms, sources_json FROM derived_daily_health WHERE date_local BETWEEN ? AND ?",
            ((day - timedelta(days=BASELINE_DAYS)).isoformat(), (day - timedelta(days=1)).isoformat())).fetchall()
    except sqlite3.OperationalError:
        rows = []
    resting, hrv = [], []
    for rhr, sdnn, blob in (tuple(r) for r in rows):
        try:
            sources = json.loads(blob or "{}")
        except ValueError:
            sources = {}
        if rhr and str(sources.get("resting_hr", "")).startswith("healthkit:com.apple.health"):
            resting.append(float(rhr))
        if sdnn and sdnn > 0 and str(sources.get("hrv_sdnn_ms", "")).startswith("healthkit:com.apple.health"):
            hrv.append(math.log(sdnn))
    out: dict[str, Any] = {"resting_hr": None, "ln_sdnn": None, "ln_sdnn_sd": None, "resting_n": len(resting), "hrv_n": len(hrv)}
    if len(resting) >= MIN_BASELINE:
        out["resting_hr"] = median(resting)
    if len(hrv) >= MIN_BASELINE:
        middle = median(hrv)
        out["ln_sdnn"] = middle
        out["ln_sdnn_sd"] = max(1.4826 * median(abs(v - middle) for v in hrv), HRV_MAD_FLOOR)
    return out


def recovery_windows(workouts: Iterable[tuple], since: float, until: float) -> list[tuple[float, float]]:
    """The after-workout windows touching [since, until). workouts are (start, end, TRIMP or None, ...)."""
    items = sorted(workouts, key=lambda w: w[0])
    out = []
    for start, end, trimp, *_ in items:
        if end >= until or end + RECOVERY_LONG_MIN * 60 <= since:
            continue
        earlier = [w[2] for w in items if start - RECOVERY_HISTORY_DAYS * 86400 <= w[0] < start and w[2] is not None]
        long = (trimp is not None and len(earlier) >= RECOVERY_MIN_SESSIONS
                and trimp > percentile(earlier, RECOVERY_PERCENTILE))
        out.append((end, end + (RECOVERY_LONG_MIN if long else RECOVERY_MIN) * 60))
    return out


def _overlap(a: float, b: float, intervals: Iterable[tuple[float, float]]) -> float:
    return sum(max(0.0, min(b, y) - max(a, x)) for x, y in intervals)


def _per_slot(points: Iterable[tuple], start: float, count: int) -> list[float]:
    """Sum per slot, per source; the largest source wins so that watch and phone are not added together."""
    sums: list[dict] = [{} for _ in range(count)]
    for item in points:
        t, value = item[0], item[1]
        source = item[2] if len(item) > 2 else ""
        i = int((t - start) // SLOT_S)
        if 0 <= i < count:
            sums[i][source] = sums[i].get(source, 0.0) + value
    return [max(s.values(), default=0.0) for s in sums]


def score_slot(hr_mean: float, base: dict, sdnn: list[float]) -> tuple[float, float | None]:
    raw = (hr_mean - base["resting_hr"] - DELTA_ZERO) / (DELTA_FULL - DELTA_ZERO) * 100
    score = max(0.0, min(100.0, raw))
    z = None
    if sdnn and base.get("ln_sdnn") is not None:
        z = max(-3.0, min(3.0, (fmean(math.log(v) for v in sdnn) - base["ln_sdnn"]) / base["ln_sdnn_sd"]))
        score = max(0.0, min(100.0, score - HRV_POINTS_PER_Z * z))
    return score, z


def compute(day_start: float, day_end: float, *, heart: list[tuple], hrv: list[tuple], steps: list[tuple],
            energy: list[tuple], sleep: list[tuple[float, float]], workouts: list[tuple[float, float]], base: dict,
            now: float | None = None, recovery: list[tuple[float, float]] | None = None) -> dict[str, Any]:
    """Pure computation of one local day. Samples are (epoch, value[, source])."""
    end = day_end if now is None else min(day_end, now)
    count = max(0, math.ceil((end - day_start) / SLOT_S))
    def around(values: list[float]) -> list[float]:
        side = max(0, QUIET_WINDOW_S // SLOT_S - 1) // 2
        return [sum(values[max(0, i - side):i + side + 1]) for i in range(len(values))]

    step_sum = around(_per_slot(steps, day_start, count))
    kcal_sum = around(_per_slot(energy, day_start, count))
    hr_slots: list[list[tuple]] = [[] for _ in range(count)]
    for item in heart:
        i = int((item[0] - day_start) // SLOT_S)
        if 0 <= i < count and 25 <= item[1] <= 230:
            hr_slots[i].append((item[0], item[1]))
    sdnn = [(item[0], item[1]) for item in hrv if item[1] > 0]
    after = recovery if recovery is not None else [(y, y + RECOVERY_MIN * 60) for _, y in workouts]
    slots = []
    for i in range(count):
        a, b = day_start + i * SLOT_S, day_start + (i + 1) * SLOT_S
        slot: dict[str, Any] = {"start": a, "state": "no_data", "score": None, "band": None}
        if _overlap(a, b, sleep) >= SLOT_S / 2:
            slot["state"] = "sleep"
        elif _overlap(a, b, workouts) > 0:
            slot["state"] = "exercise"
        elif _overlap(a, b, after) >= SLOT_S / 2:
            slot["state"] = "recovery"
        elif step_sum[i] > QUIET_MAX_STEPS or kcal_sum[i] > QUIET_MAX_ACTIVE_KCAL:
            slot["state"] = "active"
        elif hr_slots[i] and base.get("resting_hr") is not None:
            near = [v for t, v in sdnn if a - HRV_WINDOW_S <= t < b + HRV_WINDOW_S]
            score, z = score_slot(fmean(v for _, v in hr_slots[i]), base, near)
            slot.update(state="quiet", score=round(score, 1), band=band(score)[0], hrv_z=None if z is None else round(z, 2),
                        delta=round(fmean(v for _, v in hr_slots[i]) - base["resting_hr"], 2),
                        observed_until=max(t for t, _ in hr_slots[i]))
        slots.append(slot)
    return summarise(slots, base, now)


def _iso(t: float) -> str:
    return datetime.fromtimestamp(t, timezone.utc).isoformat()


def summarise(slots: list[dict], base: dict, now: float | None) -> dict[str, Any]:
    quiet = [s for s in slots if s["state"] == "quiet"]
    each = SLOT_S // 60
    minutes = {key: each * sum(s["band"] == key for s in quiet) for _, key, _ in BANDS}
    other = {state: each * sum(s["state"] == state for s in slots) for state in ("sleep", "exercise", "recovery", "active", "no_data")}
    awake = len(quiet) + sum(s["state"] == "no_data" for s in slots)
    latest = quiet[-1] if quiet else None
    current = None
    if latest:
        as_of = latest["observed_until"]
        current = {"score": round(latest["score"]), "band": latest["band"], "label": dict((k, l) for _, k, l in BANDS)[latest["band"]],
                   "as_of": _iso(as_of), "stale": now is not None and now - as_of > STALE_MINUTES * 60}
    status = "ok" if quiet else "insufficient_baseline" if base.get("resting_hr") is None else "no_quiet_data"
    return {"algorithm": ALGORITHM, "evidence_level": EVIDENCE, "status": status, "slot_minutes": SLOT_S // 60,
            "series": [{"time": _iso(s["start"]), "state": s["state"], "score": s["score"], "band": s["band"],
                        "delta": s.get("delta"), "hrv_z": s.get("hrv_z")} for s in slots],
            "current": current, "band_minutes": minutes, "other_minutes": other,
            "average": round(fmean(s["score"] for s in quiet)) if quiet else None,
            "peak": round(max(s["score"] for s in quiet)) if quiet else None,
            "coverage": None if not awake else round(len(quiet) / awake, 3),
            "baseline": {"resting_hr": base.get("resting_hr"), "resting_n": base.get("resting_n"), "hrv_n": base.get("hrv_n")}}


def refresh_staleness(payload: dict[str, Any], now: float) -> dict[str, Any]:
    """The stored result ages: recompute the stale flag when it is read."""
    current = payload.get("current")
    if current:
        age = now - datetime.fromisoformat(current["as_of"]).timestamp()
        payload = {**payload, "current": {**current, "stale": age > STALE_MINUTES * 60}}
    return {**payload, "name": display_name(), "note": NOTE, "bands": [{"upper": u, "key": k, "label": l} for u, k, l in BANDS]}

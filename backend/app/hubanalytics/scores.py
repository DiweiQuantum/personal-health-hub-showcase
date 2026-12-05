"""Daily recovery / sleep / load scores. Pure formulas + one v2 batch writer.

Source: reports/backend/HOLISTIC_BODY_MONITORING_ALGORITHMS_PART2_20261123.md §10. These are CUSTOM,
unvalidated scores (evidence_level "custom_unvalidated"), not reproductions of Garmin / WHOOP / Oura.
Every score is decomposable: components[] carries the raw value, the personal baseline, the robust
z-score, the 0-100 sub-score, the weight and the points it contributed. Missing inputs are dropped and the
remaining weights renormalised; they are listed in `missing`.

Inputs come only from derived_daily_health (one row per local date; sleep_* is the night that ended on
that date). Baselines: the 28 days before the scored day (never the day itself), robust median / MAD,
at least 14 values. HRV is compared on the ln scale. Apple SDNN only (RMSSD from other devices is a
different quantity and is never pooled). In v2 compare a 7-day mean of log SDNN (at least 4 values)
against the 28 days strictly before that window. CV of the log values is display-only.
Wrist temperature is in the weight table but has no data yet.

Recovery (0-100): HRV (+) .35, resting HR (-) .20, sleep performance .25, respiration (-) .07,
  wrist temperature (-) .07, previous day's TSB vs its own 90-day spread (+) .06.
  Requires HRV and resting-HR baselines; otherwise no score (reason recorded).
Sleep (0-100): duration vs need .45 (need = personal 28-day median, clamped to 7-9 h), efficiency .20,
  regularity (SRI) .20, onset deviation .10, deep+REM share .05. v1 (2026-11-23): efficiency, SRI and
  onset come from derived_daily_health (computed by L2 from raw HealthKit sleep samples):
    efficiency: 70 % -> 0, 90 % -> 100, linear (>= 85 % is "good" per Ohayon et al. 2017 -> 75);
    regularity: Sleep Regularity Index (Phillips et al. 2017) clipped to 0-100;
    onset: |onset - personal 28-day median onset| 0 min -> 100, >= 120 min -> 0 (needs 7 nights of history).
Load (0-21): 21 * (1 - exp(-k * TRIMP)), k chosen so the personal 90th percentile of training-day TRIMP
  (last 180 days) maps to 17.
z -> sub-score: 50 + 50/3 * z (signed so higher is better), clipped to 0-100.
"""
from __future__ import annotations

import json
import math
import sqlite3
from datetime import date, timedelta
from statistics import median, stdev
from typing import Any
from .hrv_beats import night_values

SCORES_ALGORITHM = "daily-scores-v2"
SCORES_V2_TABLE = "derived_scores_v2"
EVIDENCE = "custom_unvalidated"
BASELINE_DAYS = 28
MIN_BASELINE = 14
RECOVERY_WEIGHTS = {"hrv": 0.35, "resting_hr": 0.20, "sleep": 0.25, "respiration": 0.07,
                    "wrist_temperature": 0.07, "tsb": 0.06}
SLEEP_WEIGHTS = {"duration": 0.45, "efficiency": 0.20, "regularity": 0.20, "onset": 0.10, "stages": 0.05}
SLEEP_NEED_BOUNDS_H = (7.0, 9.0)
EFFICIENCY_RANGE = (0.70, 0.90)
ONSET_TOLERANCE_MIN = 120.0
STAGE_TARGET = 0.40            # deep + REM share of sleep scored 100 at or above this
LOAD_REF_POINT = 17.0          # p90 training-day load maps to this on the 0-21 scale
MAD_FLOOR = {"hrv": 0.05, "resting_hr": 1.0, "respiration": 0.3}   # avoid huge z on very stable series

DDL = """
CREATE TABLE IF NOT EXISTS derived_scores(
  date_local TEXT NOT NULL, score TEXT NOT NULL, value REAL, coverage REAL NOT NULL,
  components_json TEXT NOT NULL, missing_json TEXT NOT NULL, reason TEXT,
  algorithm_version TEXT NOT NULL, evidence_level TEXT NOT NULL, computed_at TEXT NOT NULL,
  PRIMARY KEY(date_local, score))
"""


def clip(x: float, lo: float, hi: float) -> float:
    return max(lo, min(hi, x))


def robust_z(value: float, history: list[float], mad_floor: float) -> tuple[float, float] | None:
    """(z, baseline median) against history (median / 1.4826*MAD); None with too little history."""
    if len(history) < MIN_BASELINE:
        return None
    med = median(history)
    mad = median(abs(h - med) for h in history) * 1.4826
    return clip((value - med) / max(mad, mad_floor), -3.0, 3.0), med


def z_to_sub(z: float) -> float:
    return clip(50.0 + 50.0 / 3.0 * z, 0.0, 100.0)


def combine(components: list[dict[str, Any]], weights: dict[str, float]) -> tuple[float | None, float, list[str]]:
    """Weighted mean of present sub-scores; adds weight/points to each component. (score, coverage, missing)."""
    present = {c["name"]: c for c in components}
    total = sum(w for name, w in weights.items() if name in present)
    missing = [name for name in weights if name not in present]
    if total <= 0:
        return None, 0.0, missing
    score = 0.0
    for name, w in weights.items():
        if name in present:
            c = present[name]
            c["weight"] = round(w / total, 3)
            c["points"] = round(c["sub_score"] * w / total, 1)
            score += c["sub_score"] * w / total
    return round(score), round(total, 2), missing


def _apple_sdnn(row: dict) -> float | None:
    value = row.get("hrv_sdnn_ms")
    if not isinstance(value, (int, float)) or isinstance(value, bool) or not math.isfinite(value) or value <= 0:
        return None
    try:
        source = json.loads(row.get("sources_json") or "{}").get("hrv_sdnn_ms", "")
    except (TypeError, ValueError, AttributeError):
        return None
    if isinstance(source, str) and (source == "healthkit:com.apple.health" or source.startswith("healthkit:com.apple.health.")):
        return value
    return None


def own_hrv(day: date, rows: dict[date, dict]) -> tuple[dict, dict | None] | None:
    """(HRV component, 7-day variation) from our nightly ln RMSSD against its own baseline, or None when this night
    (or the one before) has no value or that baseline is too short; Apple's SDNN is then used, with its own."""
    end = next((d for d in (day, day - timedelta(days=1)) if rows.get(d, {}).get("own_ln_rmssd") is not None), None)
    if end is None:
        return None

    def window(offsets):
        return [v for i in offsets if (v := rows.get(end - timedelta(days=i), {}).get("own_ln_rmssd")) is not None]

    logs, history = window(range(7)), window(range(7, 7 + BASELINE_DAYS))
    if len(logs) < 4:
        return None
    mean = sum(logs) / len(logs)
    got = robust_z(mean, history, MAD_FLOOR["hrv"])
    if got is None:
        return None
    z, med = got
    info = {"window_end": end.isoformat(), "window_count": len(logs)}
    definition = "sample_sd_log_rmssd_over_mean_log_rmssd_percent"
    variation = 100 * stdev(logs) / mean if mean else None
    component = {"name": "hrv", "source": "heartbeat_rmssd", "value": round(math.exp(mean), 1), "baseline": round(math.exp(med), 1),
                 "z": round(z, 2), "sub_score": round(z_to_sub(z), 1), **info, "baseline_count": len(history), "log_mean": mean,
                 "log_baseline_median": med, "hrv_cv7": variation, "hrv_cv7_definition": definition}
    cv = {"name": "hrv_cv7", "value": variation, "display_only": True, "hrv_cv7_definition": definition, **info}
    if end != day:
        component["from_previous_day"] = cv["from_previous_day"] = True
    return component, cv


def recovery(day: date, rows: dict[date, dict], tsb_history: list[float], *, v2: bool = False) -> dict[str, Any]:
    today = dict(rows.get(day) or {})
    # Apple writes the day's resting HR / HRV during the day, so a morning score would have none yet:
    # fall back to the previous day's values and say so (inputs_from_previous_day).
    prev_day = rows.get(day - timedelta(days=1)) or {}
    carried = [f for f in ("hrv_sdnn_ms", "resting_hr", "respiration_rpm") if not today.get(f) and prev_day.get(f)]
    if v2:
        today["hrv_sdnn_ms"] = _apple_sdnn(today)
        carried = [f for f in carried if f != "hrv_sdnn_ms"]
        if today["hrv_sdnn_ms"] is None and _apple_sdnn(prev_day) is not None:
            carried.append("hrv_sdnn_ms")
    for f in carried:
        today[f] = prev_day[f]
    window = [rows[d] for d in (day - timedelta(days=i) for i in range(1, BASELINE_DAYS + 1)) if d in rows]
    comps: list[dict[str, Any]] = []
    reason = None

    def zcomp(name: str, field: str, sign: int, transform=lambda v: v):
        value = today.get(field)
        hist = [transform(r[field]) for r in window if r.get(field)]
        if not value:
            return None
        got = robust_z(transform(value), hist, MAD_FLOOR[name])
        if got is None:
            return None
        z, med = got
        return {"name": name, "value": round(value, 1), "baseline": round(math.exp(med) if field == "hrv_sdnn_ms" else med, 1),
                "z": round(z, 2), "sub_score": round(z_to_sub(sign * z), 1)}

    cv = None
    own = own_hrv(day, rows) if v2 else None
    if own:
        hrv, cv = own
        carried = [f for f in carried if f != "hrv_sdnn_ms"]            # the component says itself when it is yesterday's
    elif v2:
        hrv = None
        if today["hrv_sdnn_ms"] is not None:
            from_previous_day = "hrv_sdnn_ms" in carried
            end = day - timedelta(days=int(from_previous_day))

            def log_window(offsets):
                return [math.log(value) for i in offsets
                        if (value := _apple_sdnn(rows.get(end - timedelta(days=i), {}))) is not None]

            logs = log_window(range(7))
            if len(logs) >= 4:
                mean = sum(logs) / len(logs)
                window_info = {"window_end": end.isoformat(), "window_count": len(logs)}
                definition = "sample_sd_log_sdnn_over_mean_log_sdnn_percent"
                cv_value = 100 * stdev(logs) / mean if mean != 0 else None
                cv = {"name": "hrv_cv7", "value": cv_value, "display_only": True,
                      "hrv_cv7_definition": definition, **window_info}
                if from_previous_day:
                    cv["from_previous_day"] = True
                baseline = log_window(range(7, 7 + BASELINE_DAYS))
                got = robust_z(mean, baseline, MAD_FLOOR["hrv"])
                if got is not None:
                    z, med = got
                    hrv = {"name": "hrv", "source": "apple_sdnn", "value": round(math.exp(mean), 1), "baseline": round(math.exp(med), 1),
                           "z": round(z, 2), "sub_score": round(z_to_sub(z), 1), **window_info,
                           "baseline_count": len(baseline), "log_mean": mean, "log_baseline_median": med,
                           "hrv_cv7": cv_value, "hrv_cv7_definition": definition}
    else:
        hrv = zcomp("hrv", "hrv_sdnn_ms", +1, math.log)
    rhr = zcomp("resting_hr", "resting_hr", -1)
    if hrv is None or rhr is None:
        reason = "baseline_insufficient" if (today.get("hrv_sdnn_ms") and today.get("resting_hr")) else "no_hrv_or_resting_hr_today"
    for c in (hrv, rhr, zcomp("respiration", "respiration_rpm", -1)):
        if c:
            comps.append(c)
    sleep_c = sleep_duration_component(day, rows)
    if sleep_c:
        comps.append({**sleep_c, "name": "sleep"})
    prev = rows.get(day - timedelta(days=1)) or {}
    if prev.get("tsb") is not None and len(tsb_history) >= MIN_BASELINE:
        mean = sum(tsb_history) / len(tsb_history)
        sd = (sum((t - mean) ** 2 for t in tsb_history) / len(tsb_history)) ** 0.5
        z = clip((prev["tsb"] - mean) / max(sd, 1.0), -3, 3)
        comps.append({"name": "tsb", "value": round(prev["tsb"], 1), "baseline": round(mean, 1), "z": round(z, 2),
                      "sub_score": round(z_to_sub(z), 1)})
    names = {"hrv_sdnn_ms": "hrv", "resting_hr": "resting_hr", "respiration_rpm": "respiration"}
    for c in comps:
        if c["name"] in {names[f] for f in carried}:
            c["from_previous_day"] = True
    if cv is not None:
        comps.append(cv)  # not in RECOVERY_WEIGHTS, even when the score cannot be computed
    if reason:
        return {"value": None, "coverage": 0.0, "components": comps, "missing": [k for k in RECOVERY_WEIGHTS
                if k not in {c["name"] for c in comps}], "reason": reason}
    value, coverage, missing = combine(comps, RECOVERY_WEIGHTS)
    return {"value": value, "coverage": coverage, "components": comps, "missing": missing,
            "reason": "inputs_from_previous_day" if carried else None}


def sleep_need_h(day: date, rows: dict[date, dict]) -> float | None:
    hist = [rows[d]["sleep_s"] / 3600 for d in (day - timedelta(days=i) for i in range(1, BASELINE_DAYS + 1))
            if d in rows and rows[d].get("sleep_s")]
    if len(hist) < 7:
        return None
    return clip(median(hist), *SLEEP_NEED_BOUNDS_H)


def sleep_duration_component(day: date, rows: dict[date, dict]) -> dict[str, Any] | None:
    slept = (rows.get(day) or {}).get("sleep_s")
    need = sleep_need_h(day, rows)
    if not slept or need is None:
        return None
    hours = slept / 3600
    return {"name": "duration", "value": round(hours, 2), "baseline": round(need, 2),
            "sub_score": round(clip(hours / need, 0, 1) * 100, 1)}


def sleep(day: date, rows: dict[date, dict]) -> dict[str, Any]:
    today = rows.get(day) or {}
    comps = []
    dur = sleep_duration_component(day, rows)
    if dur:
        comps.append(dur)
    if today.get("sleep_s") and today.get("sleep_deep_s") is not None and today.get("sleep_rem_s") is not None:
        share = (today["sleep_deep_s"] + today["sleep_rem_s"]) / today["sleep_s"]
        comps.append({"name": "stages", "value": round(share, 3), "baseline": STAGE_TARGET,
                      "sub_score": round(clip(share / STAGE_TARGET, 0, 1) * 100, 1)})
    eff = today.get("sleep_efficiency")
    if eff is not None:
        lo, hi = EFFICIENCY_RANGE
        comps.append({"name": "efficiency", "value": round(eff, 3), "baseline": hi,
                      "sub_score": round(clip((eff - lo) / (hi - lo), 0, 1) * 100, 1)})
    sri = today.get("sleep_sri")
    if sri is not None:
        comps.append({"name": "regularity", "value": round(sri, 1), "sub_score": round(clip(sri, 0, 100), 1)})
    onset = today.get("sleep_onset_min")
    hist = [rows[d]["sleep_onset_min"] for d in (day - timedelta(days=i) for i in range(1, BASELINE_DAYS + 1))
            if d in rows and rows[d].get("sleep_onset_min") is not None]
    if onset is not None and len(hist) >= 7:
        med = median(hist)
        comps.append({"name": "onset", "value": round(onset, 1), "baseline": round(med, 1),
                      "sub_score": round(clip(1 - abs(onset - med) / ONSET_TOLERANCE_MIN, 0, 1) * 100, 1)})
    if not dur:
        return {"value": None, "coverage": 0.0, "components": comps, "missing": list(SLEEP_WEIGHTS),
                "reason": "no_sleep_or_need" if not today.get("sleep_s") else "sleep_history_insufficient"}
    value, coverage, missing = combine(comps, SLEEP_WEIGHTS)
    return {"value": value, "coverage": coverage, "components": comps, "missing": missing, "reason": None}


def load_k(trimps: list[float]) -> float | None:
    training = sorted(t for t in trimps if t and t > 0)
    if len(training) < 10:
        return None
    p90 = training[min(len(training) - 1, int(round(0.9 * (len(training) - 1))))]
    return -math.log(1 - LOAD_REF_POINT / 21.0) / p90 if p90 > 0 else None


def load(day: date, rows: dict[date, dict], k: float | None) -> dict[str, Any]:
    trimp = (rows.get(day) or {}).get("trimp") or 0.0
    if k is None:
        return {"value": None, "coverage": 0.0, "components": [], "missing": ["trimp"], "reason": "load_history_insufficient"}
    value = round(21 * (1 - math.exp(-k * trimp)), 1)
    return {"value": value, "coverage": 1.0, "missing": [], "reason": None,
            "components": [{"name": "trimp", "value": round(trimp, 1), "k": round(k, 5), "sub_score": value}]}


HEALTH_COLUMNS = ("date_local", "trimp", "tsb", "resting_hr", "hrv_sdnn_ms", "sleep_s", "sleep_deep_s", "sleep_rem_s",
                  "respiration_rpm", "sleep_efficiency", "sleep_sri", "sleep_onset_min", "sources_json")


def build_scores(connection: sqlite3.Connection, today: date, computed_at: str, days: int = 400) -> dict[str, Any]:
    """Build only v2 in a savepoint, participating in any caller transaction."""
    if days < 1:
        raise ValueError("days must be positive")
    connection.execute("SAVEPOINT build_scores_v2")
    try:
        result = _build_scores(connection, today, computed_at, days)
    except BaseException:
        connection.execute("ROLLBACK TO build_scores_v2")
        connection.execute("RELEASE build_scores_v2")
        raise
    connection.execute("RELEASE build_scores_v2")
    return result


def _build_scores(connection: sqlite3.Connection, today: date, computed_at: str, days: int) -> dict[str, Any]:
    """Replace only the v2 rows within the requested date range."""
    connection.execute(DDL.replace("derived_scores(", f"{SCORES_V2_TABLE}("))
    rows: dict[date, dict] = {}
    have = {r[1] for r in connection.execute("PRAGMA table_info(derived_daily_health)")}
    cols = [c for c in HEALTH_COLUMNS if c in have]
    for r in connection.execute(f"SELECT {', '.join(cols)} FROM derived_daily_health"):
        rows[date.fromisoformat(r[0])] = dict(zip(cols, r))
    for night, value in night_values(connection).items():
        if night in rows:
            rows[night]["own_ln_rmssd"] = value
    first = today - timedelta(days=days - 1)
    connection.execute(f"DELETE FROM {SCORES_V2_TABLE} WHERE date_local BETWEEN ? AND ?", (first.isoformat(), today.isoformat()))
    counts = {"recovery": 0, "sleep": 0, "load": 0}
    day = first
    while day <= today:
        tsb_hist = [rows[d]["tsb"] for d in (day - timedelta(days=i) for i in range(2, 92))
                    if d in rows and rows[d].get("tsb") is not None]
        k = load_k([rows[d].get("trimp") for d in (day - timedelta(days=i) for i in range(1, 181)) if d in rows])
        if day in rows:
            for name, result in (("recovery", recovery(day, rows, tsb_hist, v2=True)), ("sleep", sleep(day, rows)),
                                 ("load", load(day, rows, k))):
                connection.execute(
                    f"INSERT INTO {SCORES_V2_TABLE}(date_local, score, value, coverage, components_json, missing_json, reason,"
                    " algorithm_version, evidence_level, computed_at) VALUES (?,?,?,?,?,?,?,?,?,?)",
                    (day.isoformat(), name, result["value"], result["coverage"],
                     json.dumps(result["components"], ensure_ascii=False), json.dumps(result["missing"]),
                     result["reason"], SCORES_ALGORITHM, EVIDENCE, computed_at))
                counts[name] += result["value"] is not None
        day += timedelta(days=1)
    return {"algorithm": SCORES_ALGORITHM, "scored_days": counts}


def read_score_rows(connection: sqlite3.Connection, since: str, until: str | None = None) -> list[tuple]:
    """Prefer each v2 date/metric row even when its value is null; tolerate absent tables."""
    columns = "date_local, score, value, coverage, components_json, missing_json, reason, algorithm_version, evidence_level"
    tables = {r[0] for r in connection.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    selected = {}
    for table in ("derived_scores", SCORES_V2_TABLE):
        if table not in tables:
            continue
        sql = f"SELECT {columns} FROM {table} WHERE date_local >= ?"
        params = [since]
        if until is not None:
            sql += " AND date_local <= ?"
            params.append(until)
        for row in connection.execute(sql, params):
            selected[(row[0], row[1])] = tuple(row)
    return [selected[key] for key in sorted(selected)]

"""L2 derived layer: long-lived, versioned tables recomputable from L1.

Tables (CREATE TABLE IF NOT EXISTS, outside the numbered migrations; dropping them loses
nothing that cannot be recomputed):
  derived_session_features  one row per canonical session: zones, Edwards/Banister TRIMP, NP,
                            mean-maximal power, efficiency factor, decoupling, IF/TSS (if FTP)
  derived_daily_health      one row per local day: resting HR, HRV, sleep, steps, energy, SpO2,
                            respiration, VO2max, weight, glucose distribution, load (TRIMP/CTL/ATL/TSB)
  derived_period_summary    ISO weeks (Monday) and calendar months: volume, load, monotony/strain,
                            health means, pooled glucose metrics, best power

Every row carries algorithm_version, params_hash and computed_at. Session features are
incremental: a row is recomputed only when its input fingerprint (chosen streams, summary
fields, parameters, algorithm version) changes. Daily and period tables are rebuilt each run.

Source choice per daily field (daily-health-v4, 2026-11-23, user decision): HealthKit raw samples
only, Apple Watch / iPhone first. intervals.icu is a workout reference only; its wellness values
(vendor-computed; resting HR had 41/392 values > 85 bpm next to Apple values of 60-75) are no longer
used for daily health. Vendor scores (sleep score) are not imported: the hub computes its own sleep
metrics from the raw sleep stages and heart-rate samples (sleeping HR, onset/offset, WASO, efficiency,
Sleep Regularity Index). The source used for each field is stored in sources_json. Sources are never averaged.
"""
from __future__ import annotations

import hashlib
import json
import math
from bisect import bisect_left, bisect_right
import sqlite3
import statistics
from collections import defaultdict
from datetime import date, datetime, timedelta, timezone
from typing import Any
from zoneinfo import ZoneInfo

from ..reconcile import SOURCE_PRIORITY, canonical_activities
from .scores import build_scores
from .core import BASELINE_ALGORITHM, banister_trimp, robust_baseline
from .heart_zones import confirmed_zone_parameters
from .load import ALGORITHM_VERSION as LOAD_CANDIDATE_ALGORITHM, session_load, fit_trimp_to_tss
from .features import (DAILY_ALGORITHM, merge_cgm_sources, PERIOD_ALGORITHM, SESSION_ALGORITHM, decoupling, glucose_summary, gmi,
                       hr_zones, mean_max, merge_intervals, monotony_strain, nominal_interval_s, normalized_power,
                       to_grid, tss)

SPORT = {"cycling": "ride", "ride": "ride", "road_biking": "ride", "virtualride": "ride", "mountain_biking": "ride",
         "gravel_cycling": "ride", "indoor_cycling": "ride", "running": "run", "run": "run", "trail_running": "run",
         "treadmill_running": "run", "swimming": "swim", "lap_swimming": "swim", "open_water_swimming": "swim",
         "walking": "walk", "hiking": "walk", "rowing": "row", "weighttraining": "strength", "举重训练": "strength",
         "strength_training": "strength", "unknown": "unknown"}

HR_NAMES = ("heart_rate", "heartrate")
POWER_NAMES = ("power", "watts")
SPEED_NAMES = ("enhanced_speed", "speed", "velocity_smooth")
# (time stream name, its time_basis, companion time_basis), in preference order
TIME_AXES = (("timestamp", "aligned_timestamp", "aligned_timestamp"),
             ("timestamp", "sample_index", "sample_index"),
             ("timestamp", "utc_timestamp", "aligned_to_timestamp"),
             ("time", "provider_time_stream", "provider_time_stream"))

# intervals.icu wellness metric -> daily field
INTERVALS_FIELDS = {"restingHR": "resting_hr", "avgSleepingHR": "sleeping_hr", "hrvSDNN": "hrv_sdnn_ms",
                    "hrv": "hrv_rmssd_ms", "sleepSecs": "sleep_s", "DeepSleep": "sleep_deep_s",
                    "REMSleep": "sleep_rem_s", "sleepScore": "sleep_score", "steps": "steps",
                    "ActiveEnergy": "active_kcal", "spO2": "spo2_pct", "respiration": "respiration_rpm",
                    "vo2max": "vo2max", "weight": "weight_kg"}
# plausibility ranges; values outside are dropped and listed under sources_json["rejected"]
PLAUSIBLE = {"resting_hr": (25, 120), "sleeping_hr": (25, 130), "hrv_sdnn_ms": (3, 300), "hrv_rmssd_ms": (3, 300),
             "sleep_s": (0, 20 * 3600), "sleep_deep_s": (0, 12 * 3600), "sleep_rem_s": (0, 12 * 3600),
             "sleep_score": (0, 100), "steps": (0, 150000), "active_kcal": (0, 15000), "spo2_pct": (70, 100),
             "respiration_rpm": (4, 40), "vo2max": (10, 95), "weight_kg": (25, 300),
             "sleeping_hr_min": (20, 130), "sleep_onset_min": (-1080, 1080), "sleep_offset_min": (-1080, 1080),
             "sleep_in_bed_s": (0, 20 * 3600), "sleep_waso_s": (0, 12 * 3600), "sleep_efficiency": (0, 1),
             "sleep_sri": (-100, 100)}
HEALTH_FIELDS = list(INTERVALS_FIELDS.values())   # column names (INTERVALS_FIELDS is no longer read for daily health)
GLUCOSE_COLUMNS = ("glucose_n", "glucose_coverage", "glucose_mean", "glucose_sd", "glucose_cv", "tir_70_180",
                   "titr_70_140", "tbr_70", "tbr_54", "tar_180", "tar_250")

HK = "HKQuantityTypeIdentifier"
HK_MEAN = {f"{HK}RestingHeartRate": ("resting_hr", 1.0), f"{HK}HeartRateVariabilitySDNN": ("hrv_sdnn_ms", 1.0),
           f"{HK}HeartRateVariabilityRMSSD": ("hrv_rmssd_ms", 1.0), f"{HK}OxygenSaturation": ("spo2_pct", 100.0),
           f"{HK}RespiratoryRate": ("respiration_rpm", 1.0)}
HK_SUM = {f"{HK}StepCount": "steps", f"{HK}ActiveEnergyBurned": "active_kcal"}
HK_LAST = {f"{HK}VO2Max": "vo2max", f"{HK}BodyMass": "weight_kg"}
HK_GLUCOSE = f"{HK}BloodGlucose"
HK_SLEEP = "HKCategoryTypeIdentifierSleepAnalysis"
SENSOR_GAP_S = 3 * 3600  # CGM gap treated as a sensor change / restart
SLEEP_ASLEEP = {1, 3, 4, 5}  # asleepUnspecified, core, deep, REM (HKCategoryValueSleepAnalysis)
# Per-field sources that are never used. Garmin Connect writes a "resting heart rate" sample at
# 00:00 only on workout days with values of 80-124 bpm (seen 2026-10-24..11-22 next to Apple
# Watch values of 58-80); it is not a resting measurement.
EXCLUDED_SOURCES = {"resting_hr": {"com.garmin.connect.mobile"}}
# Vendor estimates taken only from Apple's own algorithm (other apps write their own models)
APPLE_ONLY_FIELDS = {"vo2max"}
HK_HR = f"{HK}HeartRate"
SLEEP_IN_BED, SLEEP_AWAKE = 0, 2
SLEEP_EPISODE_GAP_S = 3600      # asleep segments closer than this form one sleep episode
SLEEPING_HR_MIN_SAMPLES = 10
SRI_NIGHTS = 7                  # Sleep Regularity Index window (Phillips et al. 2017), 1-min epochs
# Columns computed from raw sleep / heart-rate samples (added in daily-health-v4)
SLEEP_DETAIL_FIELDS = ("sleeping_hr_min", "sleep_onset_min", "sleep_offset_min", "sleep_in_bed_s", "sleep_waso_s",
                       "sleep_efficiency", "sleep_sri")


def source_rank(source: str) -> int:
    """0 = Apple Watch / iPhone (com.apple.health.<device id>), 1 = any other app."""
    return 0 if source.startswith("com.apple.health") else 1

DDL = """
CREATE TABLE IF NOT EXISTS derived_session_features(
  activity_id INTEGER PRIMARY KEY, group_id INTEGER, date_local TEXT NOT NULL, start_time_utc TEXT,
  sport TEXT NOT NULL, activity_type TEXT, duration_s REAL, distance_m REAL, elevation_gain_m REAL,
  avg_hr REAL, max_hr REAL, trimp_banister REAL, stream_activity_id INTEGER, stream_source TEXT,
  hr_s INTEGER NOT NULL, avg_hr_stream REAL, zone_s_json TEXT, edwards_trimp REAL,
  power_s INTEGER NOT NULL, avg_power_w REAL, np_w REAL, mmp_json TEXT, efficiency_factor REAL, ef_basis TEXT,
  decoupling_pct REAL, ftp_w REAL, intensity_factor REAL, tss REAL, flags_json TEXT NOT NULL,
  input_fingerprint TEXT NOT NULL, algorithm_version TEXT NOT NULL, params_hash TEXT NOT NULL, computed_at TEXT NOT NULL);
CREATE INDEX IF NOT EXISTS derived_session_features_date ON derived_session_features(date_local);
CREATE TABLE IF NOT EXISTS derived_session_load_candidate(
  activity_id INTEGER PRIMARY KEY, date_local TEXT NOT NULL, sport TEXT NOT NULL,
  elapsed_duration_s REAL NOT NULL, active_duration_s REAL NOT NULL, np_w REAL,
  ftp_w REAL, intensity_factor REAL, tss_points REAL, trimp_points REAL,
  trimp_samples INTEGER NOT NULL, fallback TEXT NOT NULL, flags_json TEXT NOT NULL,
  parameters_json TEXT NOT NULL, algorithm_version TEXT NOT NULL, computed_at TEXT NOT NULL,
  input_fingerprint TEXT, tss_duration_s REAL, trimp_duration_s REAL);
CREATE INDEX IF NOT EXISTS derived_session_load_candidate_date ON derived_session_load_candidate(date_local);
CREATE TABLE IF NOT EXISTS derived_daily_load_candidate(
  date_local TEXT PRIMARY KEY, sessions INTEGER NOT NULL, cycling_tss_points REAL,
  cycling_trimp_points REAL, fallback_sessions INTEGER NOT NULL, load_by_sport_json TEXT NOT NULL,
  ctl_42 REAL, atl_7 REAL, tsb REAL, mixed_units_summed INTEGER NOT NULL DEFAULT 0,
  algorithm_version TEXT NOT NULL, computed_at TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS derived_daily_health(
  date_local TEXT PRIMARY KEY, sessions INTEGER NOT NULL, trimp REAL, ctl REAL, atl REAL, tsb REAL,
  resting_hr REAL, sleeping_hr REAL, hrv_sdnn_ms REAL, hrv_rmssd_ms REAL, sleep_s REAL, sleep_deep_s REAL,
  sleep_rem_s REAL, sleep_score REAL, steps REAL, active_kcal REAL, spo2_pct REAL, respiration_rpm REAL,
  vo2max REAL, weight_kg REAL, glucose_n INTEGER, glucose_coverage REAL, glucose_mean REAL, glucose_sd REAL,
  glucose_cv REAL, tir_70_180 REAL, titr_70_140 REAL, tbr_70 REAL, tbr_54 REAL, tar_180 REAL, tar_250 REAL,
  sources_json TEXT NOT NULL, algorithm_version TEXT NOT NULL, params_hash TEXT NOT NULL, computed_at TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS derived_period_summary(
  period_type TEXT NOT NULL, period_start TEXT NOT NULL, period_end TEXT NOT NULL, complete INTEGER NOT NULL,
  days_elapsed INTEGER NOT NULL, sessions INTEGER NOT NULL, duration_s REAL NOT NULL, distance_m REAL NOT NULL,
  elevation_gain_m REAL NOT NULL, trimp REAL NOT NULL, edwards_trimp REAL NOT NULL, tss REAL,
  monotony REAL, strain REAL, ctl_end REAL, atl_end REAL, tsb_end REAL,
  resting_hr_mean REAL, hrv_sdnn_mean REAL, hrv_rmssd_mean REAL, sleep_s_mean REAL, steps_mean REAL,
  health_days INTEGER NOT NULL, glucose_days INTEGER NOT NULL, glucose_mean REAL, glucose_cv REAL,
  tir_70_180 REAL, titr_70_140 REAL, tbr_70 REAL, tbr_54 REAL, tar_180 REAL, glucose_coverage REAL, gmi REAL,
  by_sport_json TEXT NOT NULL, mmp_json TEXT NOT NULL,
  algorithm_version TEXT NOT NULL, params_hash TEXT NOT NULL, computed_at TEXT NOT NULL,
  PRIMARY KEY(period_type, period_start));
"""


def ensure_tables(connection: sqlite3.Connection, *, candidates: bool = True, legacy: bool = True) -> None:
    for statement in DDL.strip().split(";"):
        if statement.strip() and (candidates if "_candidate" in statement else legacy):
            connection.execute(statement)
    if legacy:
        have = {r[1] for r in connection.execute("PRAGMA table_info(derived_daily_health)")}
        for column in SLEEP_DETAIL_FIELDS:
            if column not in have:
                connection.execute(f"ALTER TABLE derived_daily_health ADD COLUMN {column} REAL")
    if candidates:
        have = {r[1] for r in connection.execute("PRAGMA table_info(derived_session_load_candidate)")}
        for column, kind in (("input_fingerprint", "TEXT"), ("tss_duration_s", "REAL"), ("trimp_duration_s", "REAL")):
            if column not in have:
                connection.execute(f"ALTER TABLE derived_session_load_candidate ADD COLUMN {column} {kind}")


def _hash(obj: Any) -> str:
    return hashlib.sha256(json.dumps(obj, sort_keys=True, default=str).encode()).hexdigest()[:16]


def sport_of(activity_type: str | None) -> str:
    key = (activity_type or "unknown").strip().lower()
    return SPORT.get(key, SPORT.get(activity_type or "", "other"))


# --- streams ----------------------------------------------------------------------------

def _epoch(value: Any) -> float | None:
    if isinstance(value, (int, float)):
        return float(value)
    if not isinstance(value, str):
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.timestamp()


def _num(value: Any, low: float, high: float) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return float(value) if low <= value <= high else None


def stream_index(connection: sqlite3.Connection) -> dict[int, list[tuple]]:
    """activity_id -> [(stream id, name, time_basis, byte length)] (metadata only)."""
    out: dict[int, list[tuple]] = defaultdict(list)
    for sid, aid, name, basis, size in connection.execute(
            "SELECT id, activity_id, stream_name, time_basis, length(values_json) FROM activity_streams"
            " WHERE stream_name IN ('timestamp','time','heart_rate','heartrate','power','watts',"
            "'enhanced_speed','speed','velocity_smooth')"):
        out[aid].append((sid, name, basis, size))
    return out


def choose_axis(meta: list[tuple], required_role: str | None = None) -> tuple[tuple, dict[str, int]] | None:
    """Pick a time axis and the stream ids that go with it, or None."""
    for time_name, time_basis, companion in TIME_AXES:
        times = [m for m in meta if m[1] == time_name and m[2] == time_basis]
        if not times:
            continue
        picked = {"time": max(times)[0]}
        for role, names in (("hr", HR_NAMES), ("power", POWER_NAMES), ("speed", SPEED_NAMES)):
            for name in names:
                rows = [m for m in meta if m[1] == name and m[2] == companion]
                if rows:
                    picked[role] = max(rows)[0]
                    break
        if (required_role in picked if required_role else "hr" in picked or "power" in picked):
            return (time_name, time_basis, companion), picked
    return None


def load_grids(connection: sqlite3.Connection, picked: dict[str, int]) -> dict[str, dict[int, float]]:
    raw = {role: json.loads(connection.execute("SELECT values_json FROM activity_streams WHERE id=?", (sid,)).fetchone()[0])
           for role, sid in picked.items()}
    times = [_epoch(t) for t in raw["time"]]
    limits = {"hr": (31, 240), "power": (0, 2500), "speed": (0, 30)}
    grids = {}
    for role in ("hr", "power", "speed"):
        if role not in raw:
            continue
        # missing / implausible samples are dropped first, so a short dropout is filled like any gap <= 10 s
        pairs = sorted(((t, x) for t, x in ((t, _num(v, *limits[role])) for t, v in zip(times, raw[role]))
                        if t is not None and x is not None), key=lambda p: p[0])
        grids[role] = to_grid([p[0] for p in pairs], [p[1] for p in pairs])
    return grids


def session_features(grids: dict[str, dict[int, float]], sport: str, hr_max: float | None) -> dict[str, Any]:
    hr, power, speed = grids.get("hr", {}), grids.get("power", {}), grids.get("speed", {})
    out: dict[str, Any] = {"hr_s": len(hr), "power_s": len(power)}
    out["avg_hr_stream"] = statistics.fmean(hr.values()) if hr else None
    zones = hr_zones(hr, hr_max)
    out["zone_s"] = zones["zone_s"] if zones else None
    out["edwards_trimp"] = zones["edwards_trimp"] if zones else None
    out["avg_power_w"] = statistics.fmean(power.values()) if power else None
    out["np_w"] = normalized_power(power) if power else None
    out["mmp"] = mean_max(power) if power else {}
    out["efficiency_factor"] = out["ef_basis"] = out["decoupling_pct"] = None
    if sport == "ride" and power:
        if out["np_w"] and out["avg_hr_stream"]:
            out["efficiency_factor"], out["ef_basis"] = out["np_w"] / out["avg_hr_stream"], "np_per_hr"
        out["decoupling_pct"] = decoupling(power, hr)
    elif sport == "run" and speed:
        moving = {s: v for s, v in speed.items() if v > 0.5}
        common = [s for s in moving if s in hr]
        if len(common) >= 600:
            out["efficiency_factor"] = (statistics.fmean(moving[s] for s in common) * 60.0 /
                                        statistics.fmean(hr[s] for s in common))
            out["ef_basis"] = "m_per_min_per_hr"
        out["decoupling_pct"] = decoupling(moving, hr)
    return out


def ftp_on(connection: sqlite3.Connection, day: str) -> float | None:
    row = connection.execute(
        "SELECT value_json FROM athlete_settings_history WHERE setting_name='ftp_w' AND effective_from<=?"
        " AND (effective_to IS NULL OR effective_to>?) ORDER BY effective_from DESC,id DESC LIMIT 1", (day, day)).fetchone()
    try:
        value = float(json.loads(row[0])) if row else None
    except (TypeError, ValueError):
        return None
    return value if value and value > 0 else None


def _write_candidate_session(connection, session, sport, choices, ftp, params, existing, computed_at):
    aid, day = session["activity_id"], session["date_local"]
    zones = confirmed_zone_parameters(connection, date.fromisoformat(day), sport)
    hr_rest = zones["hr_rest"] if zones["hr_rest"] is not None else params.get("hr_rest")
    hr_max = zones["hr_max"] if zones["hr_max"] is not None else params.get("hr_max")
    if not all(isinstance(v, (int, float)) and math.isfinite(v) and v > 0 for v in (hr_rest, hr_max)) or hr_rest >= hr_max:
        hr_rest = hr_max = None
    ftp = ftp if sport == "ride" and ftp is not None and math.isfinite(ftp) else None
    elapsed = session.get("duration_s")
    if elapsed is not None and (not math.isfinite(elapsed) or elapsed < 0):
        elapsed = None
    opts = {"sport": sport, "hr_rest": hr_rest, "hr_max": hr_max, "ftp_w": ftp,
            "sex": params.get("sex"), "trimp_k_override": params.get("trimp_k_override"), "elapsed_duration_s": elapsed}
    avg_hr = session.get("average_hr_bpm")
    raw = {}
    for role, axis in choices.items():
        raw[role] = tuple(connection.execute("SELECT values_json FROM activity_streams WHERE id=?", (axis[1][key],)).fetchone()[0]
                          for key in ('time', role))
    fingerprint = _hash({"day": day, "options": opts, "raw": raw, "avg_hr": avg_hr, "version": LOAD_CANDIDATE_ALGORITHM})
    if existing == fingerprint:
        return
    points = {}
    flags = []
    for role, (time_blob, values_blob) in raw.items():
        try:
            times, values = json.loads(time_blob), json.loads(values_blob)
            if not isinstance(times, list) or not isinstance(values, list) or len(values) != len(times):
                raise ValueError("unaligned_streams")
            label, limits = ("power_w", (0, 2500)) if role == "power" else ("hr_bpm", (31, 240))
            for t, v in zip(times, values):
                second = _epoch(t) if not isinstance(t, bool) else None
                if second is None or not math.isfinite(second):
                    continue
                if (value := _num(v, *limits)) is not None:
                    points.setdefault(second, {"timestamp": second})[label] = value
        except (ValueError, TypeError, KeyError, OverflowError):
            if "stream_parse_error" not in flags:
                flags.append("stream_parse_error")
    candidate_samples = list(points.values())
    candidate = session_load(candidate_samples, **opts)
    if not any("hr_bpm" in point for point in candidate_samples) and hr_rest is not None:
        candidate["trimp"] = banister_trimp(elapsed, avg_hr, hr_rest, hr_max, candidate["parameters"]["trimp_k"])
        if candidate["trimp"] is not None:
            candidate["trimp_duration_s"] = elapsed
            flags.append("average_hr_fallback")
    connection.execute("INSERT OR REPLACE INTO derived_session_load_candidate"
                       " (activity_id,date_local,sport,elapsed_duration_s,active_duration_s,np_w,ftp_w,intensity_factor,"
                       " tss_points,trimp_points,trimp_samples,fallback,flags_json,parameters_json,algorithm_version,"
                       " computed_at,input_fingerprint,tss_duration_s,trimp_duration_s) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                       (aid, day, sport, candidate["elapsed_duration_s"], candidate["active_duration_s"],
                        candidate["np_w"], candidate["ftp_w"], candidate["intensity_factor"], candidate["tss"],
                        candidate["trimp"], candidate["trimp_samples"], candidate["fallback"],
                        json.dumps(flags + candidate["flags"]), json.dumps(candidate["parameters"], sort_keys=True),
                        LOAD_CANDIDATE_ALGORITHM, computed_at, fingerprint, candidate["tss_duration_s"], candidate["trimp_duration_s"]))


def update_session_features(connection: sqlite3.Connection, sessions: list[dict], params: dict,
                            computed_at: str, candidate_params: dict | None = None, *, candidate_mode: str = "both") -> dict[str, int]:
    params_hash = _hash({**params, "algorithm": SESSION_ALGORITHM})
    members: dict[int, list[tuple[int, str]]] = defaultdict(list)
    for gid, aid, source in connection.execute(
            "SELECT m.group_id, a.id, a.source_system FROM canonical_activity_members m JOIN activities a ON a.id=m.activity_id"):
        members[gid].append((aid, source))
    meta = stream_index(connection)
    existing = (dict(connection.execute("SELECT activity_id, input_fingerprint FROM derived_session_features"))
                if candidate_mode != "candidate" else {})
    stats = {"sessions": len(sessions), "recomputed": 0, "unchanged": 0, "removed": 0}
    existing_candidates = (dict(connection.execute("SELECT activity_id,input_fingerprint FROM derived_session_load_candidate"))
                           if candidate_mode != "legacy" else {})
    keep = set()
    for s in sessions:
        aid = s["activity_id"]
        keep.add(aid)
        sport = sport_of(s.get("activity_type"))
        candidates = sorted(members.get(s["group_id"], [(aid, s["source_system"])]),
                            key=lambda m: (SOURCE_PRIORITY.get(m[1], 9), m[0]))
        choice = None
        for cand_id, cand_source in candidates:
            axis = choose_axis(meta.get(cand_id, []))
            if axis:
                choice = (cand_id, cand_source, axis)
                break
        ftp = ftp_on(connection, s["date_local"])
        if candidate_mode != "legacy":
            selected = {}
            for role in (("hr", "power") if sport == "ride" else ("hr",)):
                for cand_id, _ in candidates:
                    if (axis := choose_axis(meta.get(cand_id, []), role)) is not None:
                        selected[role] = axis
                        break
            _write_candidate_session(connection, s, sport, selected, ftp, candidate_params or params,
                                     existing_candidates.get(aid), computed_at)
        if candidate_mode == "candidate":
            continue
        summary = {k: s.get(k) for k in ("date_local", "start_time_utc", "activity_type", "duration_s", "distance_m",
                                         "elevation_gain_m", "average_hr_bpm", "max_hr_bpm")}
        stream_sig = None
        if choice:
            picked = choice[2][1]
            stream_sig = sorted((role, sid, next(m[3] for m in meta[choice[0]] if m[0] == sid)) for role, sid in picked.items())
        fingerprint = _hash({"summary": summary, "streams": stream_sig, "ftp": ftp, "params": params_hash,
                             "group": s["group_id"], "algorithm": SESSION_ALGORITHM})
        if existing.get(aid) == fingerprint:
            stats["unchanged"] += 1
            continue
        flags = list(s.get("flags") or [])
        feats: dict[str, Any] = {"hr_s": 0, "power_s": 0}
        if choice:
            try:
                feats = session_features(load_grids(connection, choice[2][1]), sport, params.get("hr_max"))
            except (ValueError, TypeError, KeyError, json.JSONDecodeError):
                flags.append("stream_parse_error")
                feats = {"hr_s": 0, "power_s": 0}
        if choice is None:
            flags.append("no_streams")
        intensity, stress = tss(s.get("duration_s") or 0, feats.get("np_w"), ftp)
        trimp = banister_trimp(s.get("duration_s"), s.get("average_hr_bpm"), params.get("hr_rest"),
                               params.get("hr_max"), params.get("k", 1.92))
        connection.execute(
            "INSERT OR REPLACE INTO derived_session_features VALUES"
            " (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (aid, s["group_id"], s["date_local"], s.get("start_time_utc"), sport, s.get("activity_type"),
             s.get("duration_s"), s.get("distance_m"), s.get("elevation_gain_m"), s.get("average_hr_bpm"),
             s.get("max_hr_bpm"), trimp, choice[0] if choice else None, choice[1] if choice else None,
             feats.get("hr_s", 0), feats.get("avg_hr_stream"),
             json.dumps(feats["zone_s"]) if feats.get("zone_s") else None, feats.get("edwards_trimp"),
             feats.get("power_s", 0), feats.get("avg_power_w"), feats.get("np_w"),
             json.dumps(feats["mmp"]) if feats.get("mmp") else None, feats.get("efficiency_factor"),
             feats.get("ef_basis"), feats.get("decoupling_pct"), ftp, intensity, stress, json.dumps(flags),
             fingerprint, SESSION_ALGORITHM, params_hash, computed_at))

        stats["recomputed"] += 1
    if candidate_mode != "candidate":
        for (aid,) in connection.execute("SELECT activity_id FROM derived_session_features").fetchall():
            if aid not in keep:
                connection.execute("DELETE FROM derived_session_features WHERE activity_id=?", (aid,))
                stats["removed"] += 1
    if candidate_mode != "legacy":
        candidate_ids = [aid for (aid,) in connection.execute("SELECT activity_id FROM derived_session_load_candidate").fetchall()]
        connection.executemany("DELETE FROM derived_session_load_candidate WHERE activity_id=?",
                               [(aid,) for aid in candidate_ids if aid not in keep])
    if candidate_mode != "candidate":
        stats["with_hr_stream"], stats["with_power_stream"], stats["stream_parse_errors"] = connection.execute(
            "SELECT COALESCE(SUM(hr_s>0),0), COALESCE(SUM(power_s>0),0),"
            " COALESCE(SUM(flags_json LIKE '%stream_parse_error%'),0) FROM derived_session_features").fetchone()
    return stats


def build_candidate_daily(connection: sqlite3.Connection, today: date, computed_at: str, *, extra_rows=()) -> dict[str, Any]:
    """Compute a staging-only pooled TSS series without mixing TRIMP and TSS."""
    rows = list(connection.execute("SELECT date_local,sport,tss_points,trimp_points,trimp_samples FROM derived_session_load_candidate"
                                   " WHERE date_local<=? ORDER BY date_local,activity_id", (today.isoformat(),)))
    rows.extend(extra_rows)
    pairs = []
    fit = fit_trimp_to_tss(pairs)
    connection.execute("DELETE FROM derived_daily_load_candidate")
    by_day = defaultdict(list)
    for row in rows:
        by_day[date.fromisoformat(row[0])].append(row)
    if not by_day:
        return {"days": 0, "calibration": fit}
    first = min(by_day); ctl = atl = 0.0; count = 0; missing = 0
    # A missing training load invalidates the recursive trend, not just that day's total.
    # Start the candidate epoch on the first calibrated day; never backfill with future rides.
    started = False
    complete = True
    for i in range((today - first).days + 1):
        day = first + timedelta(days=i); items = by_day.get(day, [])
        sports = defaultdict(lambda: {"sessions": 0, "tss_points": None, "unscored_sessions": 0, "converted_sessions": 0, "trimp_points": None})
        daily = 0.0; converted = 0; direct_ride = None; missing_today = 0
        for _, sport, tss, trimp, _ in items:
            target = sports[sport]; target["sessions"] += 1
            if trimp is not None:
                target["trimp_points"] = (target["trimp_points"] or 0) + trimp
            if tss is not None and sport == 'ride':
                direct_ride = (direct_ride or 0) + tss
            if tss is None and trimp is not None and fit["accepted"]:
                tss = trimp * fit["slope"]
                target["converted_sessions"] += 1; converted += 1
            if tss is None:
                target["unscored_sessions"] += 1; missing_today += 1
                continue
            target["tss_points"] = (target["tss_points"] or 0) + tss
            daily += tss
        if fit["accepted"]:
            started = True
        if started and (missing_today or not fit["accepted"]):
            complete = False
        missing += missing_today
        tsb = ctl - atl
        expose = fit["accepted"] and complete
        if expose:
            ctl += (daily - ctl) * -math.expm1(-1 / 42.0)
            atl += (daily - atl) * -math.expm1(-1 / 7.0)
        connection.execute("INSERT INTO derived_daily_load_candidate VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                           (day.isoformat(), len(items), direct_ride, sports.get("ride", {}).get("trimp_points"), converted,
                            json.dumps(sports, sort_keys=True), ctl if expose else None, atl if expose else None,
                            tsb if expose else None, 0, "daily-tss-candidate-v4", computed_at))
        count += 1
        new_pairs = [(t, p) for _, sport, p, t, samples in items if sport == 'ride' and samples > 0
                     and p is not None and t is not None]
        if new_pairs:
            pairs.extend(new_pairs)
            fit = fit_trimp_to_tss(pairs)
    return {"days": count, "sessions": len(rows), "unscored_sessions": missing, "calibration": fit,
            "algorithm": "daily-tss-candidate-v4", "evidence_level": "custom_unvalidated"}


# --- HealthKit (L1 view of the raw protocol) --------------------------------------------

def healthkit_current_bodies(connection: sqlite3.Connection, types: list[str]) -> list[tuple[str, dict]]:
    """Part-0 bodies of the newest complete, non-deleted snapshot of each sample."""
    try:
        marks = ",".join("?" * len(types))
        latest: dict[tuple[str, str], tuple[int, str]] = {}
        for typ, uuid, snapshot, seq in connection.execute(
                f"SELECT type, uuid, snapshot, committed_sequence FROM healthkit_raw_complete_snapshots WHERE type IN ({marks})",
                types):
            if (typ, uuid) not in latest or seq > latest[(typ, uuid)][0]:
                latest[(typ, uuid)] = (seq, snapshot)
        out = []
        for typ, uuid, snapshot, body in connection.execute(
                f"SELECT type, uuid, snapshot, body_json FROM healthkit_raw_samples WHERE part=0 AND type IN ({marks})", types):
            if latest.get((typ, uuid), (None, None))[1] == snapshot:
                out.append((typ, json.loads(body)))
        return out
    except sqlite3.OperationalError:  # raw protocol tables not present in this database
        return []


def healthkit_window_bodies(connection: sqlite3.Connection, types: list[str], lo: float, hi: float) -> list[tuple[str, dict]]:
    """Like healthkit_current_bodies, for samples that start in [lo, hi). The database picks them, so only those are
    decoded: with the whole history a single day used to take half a minute."""
    try:
        marks = ",".join("?" * len(types))
        parts: dict[tuple, dict] = {}
        for typ, uuid, snapshot, part, expected, rowid, body in connection.execute(
                "SELECT s.type, s.uuid, s.snapshot, s.part, s.expected, s.rowid, CASE WHEN s.part=0 THEN s.body_json END"
                " FROM healthkit_raw_samples s WHERE (s.type, s.uuid) IN (SELECT type, uuid FROM healthkit_raw_samples"
                f" WHERE type IN ({marks}) AND part=0 AND json_extract(body_json,'$.start')>=? AND json_extract(body_json,'$.start')<?)"
                " AND s.part>=0 AND NOT EXISTS(SELECT 1 FROM healthkit_raw_tombstones t WHERE t.type=s.type AND t.uuid=s.uuid)",
                (*types, lo, hi)):
            found = parts.setdefault((typ, uuid, snapshot), {"parts": set(), "expected": 0, "sequence": 0, "body": None})
            found["parts"].add(part)
            found["expected"], found["sequence"] = max(found["expected"], expected), max(found["sequence"], rowid)
            if body is not None:
                found["body"] = body
    except sqlite3.OperationalError as error:
        if not str(error).startswith("no such table:"):
            raise
        return []
    latest: dict[tuple, tuple[int, str]] = {}
    for (typ, uuid, _), found in parts.items():
        if len(found["parts"]) == found["expected"] and found["body"] and found["sequence"] > latest.get((typ, uuid), (-1, ""))[0]:
            latest[(typ, uuid)] = (found["sequence"], found["body"])
    return [(typ, json.loads(body)) for (typ, _), (_, body) in latest.items()]


class _Zones:
    def __init__(self, default: str):
        self.default, self.cache = default, {}

    def local(self, epoch: float, name: str | None) -> datetime:
        key = name or self.default
        if key not in self.cache:
            try:
                self.cache[key] = ZoneInfo(key)
            except Exception:
                self.cache[key] = ZoneInfo(self.default)
        return datetime.fromtimestamp(epoch, self.cache[key])


def nightscout_readings(connection: sqlite3.Connection, since: float = 0.0,
                        until: float = float("inf")) -> list[tuple[float, float, str]]:
    """[(epoch, mg/dL, device)] from cgm_readings (written by app.nightscout_ingest); [] if absent."""
    try:
        return [(float(t), float(v), str(d or "unknown")) for t, v, d in connection.execute(
            "SELECT t, mg_dl, device FROM cgm_readings WHERE source_system='nightscout' AND t >= ? AND t < ?"
            " AND mg_dl BETWEEN 10 AND 600 ORDER BY t", (since, until if until != float("inf") else 1e12))]
    except sqlite3.OperationalError:
        return []


def _merged(intervals) -> list[list[float]]:
    out: list[list[float]] = []
    for a, b in sorted(intervals):
        if b <= a:
            continue
        if out and a <= out[-1][1]:
            out[-1][1] = max(out[-1][1], b)
        else:
            out.append([a, b])
    return out


_HR_BATCH = 900                       # heart-rate rows per batched lookup in _sleep_heart


def _main_sleep(parts: list[tuple[float, float, int]]) -> tuple[list[list[float]], list[list[float]]]:
    asleep = _merged((a, b) for a, b, c in parts if c in SLEEP_ASLEEP)
    episodes: list[list[list[float]]] = []
    for seg in asleep:
        if episodes and seg[0] - episodes[-1][-1][1] < SLEEP_EPISODE_GAP_S:
            episodes[-1].append(seg)
        else:
            episodes.append([seg])
    return asleep, max(episodes, key=lambda e: sum(b - a for a, b in e), default=[])


def _sleep_heart(connection: sqlite3.Connection, windows: list[list[float]]) -> list[tuple[float, float]]:
    """Decode current HR bodies only in the sorted, merged asleep windows."""
    if not windows:
        return []
    starts = [a for a, _ in windows]

    def in_window(t: float) -> bool:
        i = bisect_right(starts, t) - 1
        return i >= 0 and t < windows[i][1]

    heart: list[tuple[float, float]] = []
    try:
        # Raw ingestion stores JSON objects with unique keys. Stream just the start token,
        # using its JSON spelling so Python rounds fractional seconds exactly as json.loads
        # would at either edge of a half-open window.
        candidates: list[tuple[int, str, str]] = []
        for rowid, uuid, snapshot, token in connection.execute(
                "SELECT rowid, uuid, snapshot, CASE WHEN json_valid(body_json)"
                " THEN body_json -> '$.start' ELSE '' END"
                " FROM healthkit_raw_samples WHERE type=? AND part=0", (HK_HR,)):
            if token != "":  # Nonstandard JSON goes through the original Python decoder.
                if token in ("true", "false"):
                    t = float(token == "true")
                elif token and token[0] in "-0123456789":
                    t = float(token)
                else:
                    continue
                if not in_window(t):
                    continue
            candidates.append((rowid, uuid, snapshot))
        # Batched lookups (SQLite allows 999 bound parameters on old builds). The current snapshot is checked against
        # the *unfiltered* view: an older snapshot inside a window must not win over a newer one outside it.
        for i in range(0, len(candidates), _HR_BATCH):
            chunk = candidates[i:i + _HR_BATCH]
            uuids = list({uuid for _, uuid, _ in chunk})
            latest: dict[str, tuple[int, str]] = {}
            for uuid, snapshot, seq in connection.execute(
                    "SELECT uuid, snapshot, committed_sequence FROM healthkit_raw_complete_snapshots"
                    f" WHERE type=? AND uuid IN ({','.join('?' * len(uuids))})", (HK_HR, *uuids)):
                if uuid not in latest or seq > latest[uuid][0]:
                    latest[uuid] = (seq, snapshot)
            rowids = [rowid for rowid, uuid, snapshot in chunk if uuid in latest and latest[uuid][1] == snapshot]
            if not rowids:
                continue
            for (body_json,) in connection.execute(
                    f"SELECT body_json FROM healthkit_raw_samples WHERE rowid IN ({','.join('?' * len(rowids))})",
                    rowids):
                body = json.loads(body_json)
                start, value = body.get("start"), body.get("value")
                source = (body.get("source") or {}).get("bundle") or "unknown"
                if (isinstance(start, (int, float)) and isinstance(value, (int, float))
                        and source_rank(source) == 0 and 25 <= value <= 230 and in_window(float(start))):
                    heart.append((float(start), float(value)))
    except sqlite3.OperationalError:  # raw protocol tables not present in this database
        return []
    heart.sort()
    return heart


def sleep_detail(parts: list[tuple[float, float, int]], heart: list[tuple[float, float]],
                 wake_local: datetime) -> tuple[dict[str, float | None], list[list[float]]]:
    """Sleep metrics of one night from one source's raw HealthKit sleep samples.

    Main episode: asleep segments joined across gaps < SLEEP_EPISODE_GAP_S; the longest episode.
    onset/offset: its first / last asleep minute, as minutes from local midnight of the wake day
    (23:30 the evening before = -30). WASO: wake time inside the episode (offset - onset - asleep).
    Efficiency: asleep time in the episode / time in bed, where time in bed is the union of in-bed,
    awake and asleep samples around the episode; only when the source records in-bed or awake samples
    (otherwise time in bed is unknown). Sleeping HR: mean and minimum of Apple heart-rate samples
    taken while asleep in the episode (at least SLEEPING_HR_MIN_SAMPLES).
    Returns (fields, all asleep segments of the night) - the segments feed the regularity index.
    """
    asleep, main = _main_sleep(parts)
    out: dict[str, float | None] = dict.fromkeys(("sleeping_hr",) + SLEEP_DETAIL_FIELDS)
    if not main:
        return out, asleep
    onset, offset = main[0][0], main[-1][1]
    tst = sum(b - a for a, b in main)
    midnight = wake_local.replace(hour=0, minute=0, second=0, microsecond=0).timestamp()
    out["sleep_onset_min"] = round((onset - midnight) / 60, 1)
    out["sleep_offset_min"] = round((offset - midnight) / 60, 1)
    out["sleep_waso_s"] = max(0.0, offset - onset - tst)
    if any(c in (SLEEP_IN_BED, SLEEP_AWAKE) for _, _, c in parts):
        near = [(a, b) for a, b, _ in parts if b > onset - 2 * 3600 and a < offset + 2 * 3600]
        in_bed = sum(b - a for a, b in _merged(near))
        if in_bed > 0:
            out["sleep_in_bed_s"] = in_bed
            out["sleep_efficiency"] = round(min(1.0, tst / in_bed), 4)
    lo = bisect_left(heart, (onset,))
    hi = bisect_left(heart, (offset,))
    values = []
    seg_i = 0
    for t, bpm in heart[lo:hi]:
        while seg_i < len(main) and main[seg_i][1] <= t:
            seg_i += 1
        if seg_i < len(main) and main[seg_i][0] <= t:
            values.append(bpm)
    if len(values) >= SLEEPING_HR_MIN_SAMPLES:
        out["sleeping_hr"] = round(statistics.fmean(values), 1)
        out["sleeping_hr_min"] = round(min(values), 1)
    return out, asleep


def sleep_regularity(asleep_by_night: dict[date, list[list[float]]], default_tz: str) -> dict[date, float]:
    """Sleep Regularity Index (Phillips AJK et al. 2017, Sci Rep 7:3216) per wake day D.

    1-min epochs from D-7 12:00 to D 12:00 local (the SRI_NIGHTS nights ending D-6..D); SRI =
    -100 + 200 * share of epochs t with the same sleep/wake state at t + 24 h. Only when all
    SRI_NIGHTS nights have a sleep record (a missing night would look like a night awake).
    100 = identical timing every day, 0 = random.
    """
    zone = ZoneInfo(default_tz)
    out: dict[date, float] = {}
    span = SRI_NIGHTS * 1440
    for day in sorted(asleep_by_night):
        nights = [day - timedelta(days=i) for i in range(SRI_NIGHTS)]
        if not all(asleep_by_night.get(n) for n in nights):
            continue
        prev = day - timedelta(days=SRI_NIGHTS)
        start = datetime(prev.year, prev.month, prev.day, 12, tzinfo=zone).timestamp()
        state = bytearray(span)
        for n in nights:
            for a, b in asleep_by_night[n]:
                i, j = max(0, int((a - start) // 60)), min(span, int(-(-(b - start) // 60)))
                if j > i:
                    state[i:j] = b"\x01" * (j - i)
        pairs = span - 1440
        diff = int.from_bytes(bytes(state[:pairs]), "big") ^ int.from_bytes(bytes(state[1440:]), "big")
        same = pairs - bin(diff).count("1")                  # each epoch byte is 0 or 1
        out[day] = round(-100 + 200 * same / pairs, 1)
    return out


def healthkit_daily(connection: sqlite3.Connection, default_tz: str) -> tuple[dict[date, dict], dict[date, dict]]:
    """({day: {field: (value, source)}}, {day: {"readings": [...], "expected": n, "source": s}})."""
    zones = _Zones(default_tz)
    types = list(HK_MEAN) + list(HK_SUM) + list(HK_LAST) + [HK_GLUCOSE, HK_SLEEP]
    means: dict[tuple, list[float]] = defaultdict(list)
    sums: dict[tuple, float] = defaultdict(float)
    lasts: dict[tuple, tuple[float, float]] = {}
    sleep: dict[tuple, list[tuple[float, float, int]]] = defaultdict(list)
    night_tz: dict[date, str | None] = {}
    glucose: dict[str, list[tuple[float, float, date]]] = defaultdict(list)

    for typ, body in healthkit_current_bodies(connection, types):
        start, end = body.get("start"), body.get("end")
        if not isinstance(start, (int, float)):
            continue
        end = end if isinstance(end, (int, float)) else start
        source = (body.get("source") or {}).get("bundle") or "unknown"
        tz = body.get("timezone") or (body.get("metadata") or {}).get("HKTimeZone")
        value = body.get("value")
        if typ == HK_SLEEP:
            category = body.get("categoryValue")
            if category in SLEEP_ASLEEP or category in (SLEEP_IN_BED, SLEEP_AWAKE):
                wake = zones.local(end, tz)
                night = (wake - timedelta(hours=18)).date() + timedelta(days=1)
                sleep[(night, source)].append((start, end, category))
                night_tz.setdefault(night, tz)
            continue
        if not isinstance(value, (int, float)):
            continue

        day = zones.local(start, tz).date()
        if typ == HK_GLUCOSE:
            glucose["healthkit:" + source].append((start, float(value), day))
        elif typ in HK_MEAN:
            field, scale = HK_MEAN[typ]
            means[(day, field, source)].append(float(value) * scale)
        elif typ in HK_SUM:
            sums[(day, HK_SUM[typ], source)] += float(value)
        elif typ in HK_LAST:
            key = (day, HK_LAST[typ], source)
            if key not in lasts or start >= lasts[key][0]:
                lasts[key] = (start, float(value))

    fields: dict[date, dict[str, list]] = defaultdict(lambda: defaultdict(list))
    for (day, field, source), values in means.items():
        if source not in EXCLUDED_SOURCES.get(field, ()):
            fields[day][field].append((statistics.fmean(values), source, len(values)))
    for (day, field, source), total in sums.items():
        if source not in EXCLUDED_SOURCES.get(field, ()):
            fields[day][field].append((total, source, total))    # one source per day: the largest total
    for (day, field, source), (_, value) in lasts.items():
        if field in APPLE_ONLY_FIELDS and source_rank(source) != 0:
            continue
        if source not in EXCLUDED_SOURCES.get(field, ()):
            fields[day][field].append((value, source, 1))
    # sleep: one source per night. A source with stage data (a watch measurement) wins over one
    # that only reports "asleep" (e.g. AutoSleep estimates); then Apple sources; then the longest.
    nights: dict[date, tuple] = {}
    for (night, source), parts in sleep.items():
        asleep_parts = [p for p in parts if p[2] in SLEEP_ASLEEP]
        if not asleep_parts:
            continue
        total = merge_intervals((a, b) for a, b, _ in asleep_parts)
        deep = merge_intervals((a, b) for a, b, c in asleep_parts if c == 4)
        rem = merge_intervals((a, b) for a, b, c in asleep_parts if c == 5)
        staged = any(c in (3, 4, 5) for _, _, c in asleep_parts)
        rank = (staged, -source_rank(source), total, source)
        if night not in nights or rank > nights[night][0]:
            nights[night] = (rank, total, deep, rem, source, staged, parts)
    heart = _sleep_heart(connection, _merged(seg for *_, parts in nights.values() for seg in _main_sleep(parts)[1]))
    asleep_by_night: dict[date, list[list[float]]] = {}
    daily: dict[date, dict] = {}
    for day in set(fields) | set(nights):
        chosen: dict[str, tuple[float, str]] = {}
        for field, options in fields.get(day, {}).items():
            # Apple sources first (one device per day, never mixed); then the most samples / largest total
            value, source, _ = max(options, key=lambda o: (-source_rank(o[1]), o[2], o[1]))
            chosen[field] = (value, source)
        if day in nights:
            _, total, deep, rem, source, staged, parts = nights[day]
            chosen["sleep_s"] = (total, source)
            if staged:
                chosen["sleep_deep_s"], chosen["sleep_rem_s"] = (deep, source), (rem, source)
            detail, asleep = sleep_detail(parts, heart, zones.local(max(b for _, b, _ in parts), night_tz.get(day)))
            asleep_by_night[day] = asleep
            for field, value in detail.items():
                if value is not None:
                    chosen[field] = (value, source if field != "sleeping_hr" and field != "sleeping_hr_min"
                                     else source + "+heart_rate")
        daily[day] = chosen
    for day, sri in sleep_regularity(asleep_by_night, default_tz).items():
        daily.setdefault(day, {})["sleep_sri"] = (sri, daily[day].get("sleep_s", (None, "healthkit"))[1])

    return daily, glucose_by_day(connection, glucose, zones)


def glucose_by_day(connection: sqlite3.Connection, glucose: dict, zones: "_Zones") -> dict[date, dict]:
    """{day: {"readings", "source", "expected", "flags"}} of the merged series. `glucose` holds the HealthKit
    readings by source; Nightscout's are added here (same sensor, merged without duplicates)."""
    for t, v, device in nightscout_readings(connection):
        glucose[f"nightscout:{device}"].append((t, v, zones.local(t, None).date()))
    merged, used = merge_cgm_sources(dict(glucose))
    glucose_days: dict[date, dict] = {}
    for source, readings in ({"+".join(used): merged} if merged else {}).items():
        interval = nominal_interval_s([t for t, _, _ in readings])
        # CGM readings are least accurate in the first 24 h of a sensor. A sensor (re)start is the first
        # reading, or a reading after a gap of >= SENSOR_GAP_S. Days touching that window are flagged,
        # never altered or dropped.
        flagged: set[date] = set()
        session_start = previous = None
        for t, _, day in sorted(readings):
            if previous is None or t - previous >= SENSOR_GAP_S:
                session_start = t
            if t - session_start < 86400:
                flagged.add(day)
            previous = t
        by_day: dict[date, list[float]] = defaultdict(list)
        for _, value, day in readings:
            by_day[day].append(value)
        for day, values in by_day.items():
            if day not in glucose_days or len(values) > len(glucose_days[day]["readings"]):
                glucose_days[day] = {"readings": values, "source": source,
                                     "expected": None if interval is None else 86400.0 / interval,
                                     "flags": ["first_24h_after_sensor_start"] if day in flagged else []}
    return glucose_days


def refresh_glucose_days(connection: sqlite3.Connection, dates, default_tz: str) -> int:
    """Redo only the glucose columns of existing daily rows; everything else in them stays. Returns rows updated."""
    if not connection.execute("SELECT 1 FROM sqlite_master WHERE name='derived_daily_health'").fetchone():
        return 0                                  # no analysis has run on this database yet
    zones = _Zones(default_tz)
    glucose: dict[str, list] = defaultdict(list)
    for _, body in healthkit_current_bodies(connection, [HK_GLUCOSE]):
        start, value = body.get("start"), body.get("value")
        if isinstance(start, (int, float)) and isinstance(value, (int, float)):
            tz = body.get("timezone") or (body.get("metadata") or {}).get("HKTimeZone")
            glucose["healthkit:" + ((body.get("source") or {}).get("bundle") or "unknown")].append(
                (start, float(value), zones.local(start, tz).date()))
    by_day = glucose_by_day(connection, glucose, zones)
    updated = 0
    with connection:
        for day in dates:
            row = connection.execute("SELECT sources_json FROM derived_daily_health WHERE date_local=?", (day.isoformat(),)).fetchone()
            if row is None:
                continue
            sources = json.loads(row[0] or "{}")
            sources.pop("glucose", None)
            sources.pop("glucose_flags", None)
            found = by_day.get(day)
            gs = glucose_summary(found["readings"], found["expected"]) if found else None
            if gs:
                sources["glucose"] = found["source"]
                if found.get("flags"):
                    sources["glucose_flags"] = found["flags"]
            values = [None] * len(GLUCOSE_COLUMNS) if not gs else [gs[k] for k in (
                "n", "coverage", "mean", "sd", "cv", "tir_70_180", "titr_70_140", "tbr_70", "tbr_54", "tar_180", "tar_250")]
            connection.execute(f"UPDATE derived_daily_health SET {', '.join(c + '=?' for c in GLUCOSE_COLUMNS)}, sources_json=?"
                               " WHERE date_local=?", (*values, json.dumps(sources, sort_keys=True), day.isoformat()))
            updated += 1
    return updated


# --- daily and period tables ------------------------------------------------------------

def _intervals_daily(connection: sqlite3.Connection) -> dict[date, dict[str, float]]:
    out: dict[date, dict[str, float]] = defaultdict(dict)
    marks = ",".join("?" * len(INTERVALS_FIELDS))
    for day, metric, value in connection.execute(
            f"SELECT date_local, metric_name, value FROM wellness_daily WHERE source_system='intervals_icu'"
            f" AND value IS NOT NULL AND metric_name IN ({marks})", list(INTERVALS_FIELDS)):
        try:
            out[date.fromisoformat(str(day)[:10])][INTERVALS_FIELDS[metric]] = float(value)
        except (TypeError, ValueError):
            continue
    return out


def build_daily(connection: sqlite3.Connection, today: date, default_tz: str,
                computed_at: str) -> tuple[dict[date, dict], dict[date, dict], dict]:
    params_hash = _hash({"algorithm": DAILY_ALGORITHM, "tz": default_tz, "plausible": PLAUSIBLE})
    hk, glucose_days = healthkit_daily(connection, default_tz)
    load = {date.fromisoformat(r[0]): r[1:] for r in connection.execute(
        "SELECT date_local, trimp, ctl, atl, tsb FROM derived_daily_load")}
    sessions = defaultdict(int)
    for (day,) in connection.execute("SELECT date_local FROM derived_session_features"):
        sessions[date.fromisoformat(day)] += 1
    for day, n in connection.execute("SELECT date_local, sessions FROM derived_daily_load"):   # incl. HealthKit workouts
        sessions[date.fromisoformat(day)] = max(sessions[date.fromisoformat(day)], n or 0)
    # every day of the load series keeps a row (rest days carry CTL/ATL/TSB), plus any day with health data
    days = sorted(d for d in set(hk) | set(glucose_days) | set(sessions) | set(load) if d <= today)
    connection.execute("DELETE FROM derived_daily_health")
    rows: dict[date, dict] = {}
    for day in days:
        row: dict[str, Any] = {}
        sources: dict[str, Any] = {}
        rejected = []
        for field in HEALTH_FIELDS + list(SLEEP_DETAIL_FIELDS):
            value, source = None, None
            if field in hk.get(day, {}):
                value, source = hk[day][field][0], "healthkit:" + hk[day][field][1]
            if value is not None:
                low, high = PLAUSIBLE[field]
                if not low <= value <= high:
                    rejected.append(field)
                    value = source = None
            row[field] = value
            if source:
                sources[field] = source
        g = glucose_days.get(day)
        gs = glucose_summary(g["readings"], g["expected"]) if g else None
        if gs:
            sources["glucose"] = g["source"]
            if g.get("flags"):
                sources["glucose_flags"] = g["flags"]
        if rejected:
            sources["rejected"] = rejected
        trimp, ctl, atl, tsb = load.get(day, (None, None, None, None))
        row.update(sessions=sessions.get(day, 0), trimp=trimp, ctl=ctl, atl=atl, tsb=tsb, glucose=gs)
        row["sources"] = sources
        rows[day] = row
        columns = (["date_local", "sessions", "trimp", "ctl", "atl", "tsb"] + HEALTH_FIELDS + list(GLUCOSE_COLUMNS)
                   + list(SLEEP_DETAIL_FIELDS) + ["sources_json", "algorithm_version", "params_hash", "computed_at"])
        values = ((day.isoformat(), row["sessions"], trimp, ctl, atl, tsb, *[row[f] for f in HEALTH_FIELDS],
                   *((None,) * len(GLUCOSE_COLUMNS) if not gs else (gs["n"], gs["coverage"], gs["mean"], gs["sd"], gs["cv"],
                     gs["tir_70_180"], gs["titr_70_140"], gs["tbr_70"], gs["tbr_54"], gs["tar_180"], gs["tar_250"])),
                   *[row[f] for f in SLEEP_DETAIL_FIELDS],
                   json.dumps(sources, sort_keys=True), DAILY_ALGORITHM, params_hash, computed_at))
        connection.execute(f"INSERT INTO derived_daily_health({', '.join(columns)}) VALUES ({','.join('?' * len(columns))})",
                           values)
    return rows, glucose_days, {"days": len(days), "healthkit_days": len(hk), "glucose_days": len(glucose_days)}


def _periods(first: date, today: date, kind: str):
    if kind == "week":
        start = first - timedelta(days=first.weekday())
        while start <= today:
            yield start, start + timedelta(days=6)
            start += timedelta(days=7)
    else:
        start = first.replace(day=1)
        while start <= today:
            nxt = (start.replace(day=28) + timedelta(days=4)).replace(day=1)
            yield start, nxt - timedelta(days=1)
            start = nxt


def _mean(values: list) -> float | None:
    values = [v for v in values if v is not None]
    return statistics.fmean(values) if values else None


def build_periods(connection: sqlite3.Connection, daily: dict[date, dict], glucose_days: dict[date, dict],
                  today: date, computed_at: str) -> dict:
    params_hash = _hash({"algorithm": PERIOD_ALGORITHM, "week_start": "monday"})
    sessions = [dict(zip(("date_local", "sport", "duration_s", "distance_m", "elevation_gain_m", "trimp", "edwards",
                          "tss", "mmp"), r)) for r in connection.execute(
        "SELECT date_local, sport, duration_s, distance_m, elevation_gain_m, trimp_banister, edwards_trimp, tss, mmp_json"
        " FROM derived_session_features")]
    load = {date.fromisoformat(r[0]): r[1:] for r in connection.execute(
        "SELECT date_local, trimp, ctl, atl, tsb FROM derived_daily_load")}
    connection.execute("DELETE FROM derived_period_summary")
    anchors = [date.fromisoformat(s["date_local"]) for s in sessions] + list(daily)
    if not anchors:
        return {"weeks": 0, "months": 0}
    first = min(anchors)
    counts = {}
    for kind in ("week", "month"):
        n = 0
        for start, end in _periods(first, today, kind):
            last = min(end, today)
            span = [start + timedelta(days=i) for i in range((last - start).days + 1)]
            ses = [s for s in sessions if start.isoformat() <= s["date_local"] <= last.isoformat()]
            by_sport: dict[str, dict[str, float]] = defaultdict(lambda: {"sessions": 0, "duration_s": 0.0,
                                                                         "distance_m": 0.0, "trimp": 0.0})
            best: dict[str, float] = {}
            for s in ses:
                b = by_sport[s["sport"]]
                b["sessions"] += 1
                b["duration_s"] += s["duration_s"] or 0
                b["distance_m"] += s["distance_m"] or 0
                b["trimp"] += s["trimp"] or 0
                for w, v in (json.loads(s["mmp"]) if s["mmp"] else {}).items():
                    if v is not None and v > best.get(w, -1):
                        best[w] = v
            tss_values = [s["tss"] for s in ses if s["tss"] is not None]
            mono = strain = None
            if kind == "week" and last == end:
                mono, strain = monotony_strain([(load.get(d) or (0.0,))[0] or 0.0 for d in span])
            end_load = load.get(last)
            health = [daily[d] for d in span if d in daily]
            readings, expected, gdays = [], 0.0, 0
            for d in span:
                g = glucose_days.get(d)
                if g:
                    readings += g["readings"]
                    gdays += 1
                    expected += g["expected"] or 0
            gs = glucose_summary(readings, expected or None) if readings else None
            # coverage over the whole elapsed period, not only days that had data
            if gs and expected and gdays:
                gs["coverage"] = min(1.0, len(readings) / (expected / gdays * len(span)))
            connection.execute(
                "INSERT INTO derived_period_summary VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (kind, start.isoformat(), end.isoformat(), int(end < today), len(span), len(ses),
                 sum(s["duration_s"] or 0 for s in ses), sum(s["distance_m"] or 0 for s in ses),
                 sum(s["elevation_gain_m"] or 0 for s in ses), sum(s["trimp"] or 0 for s in ses),
                 sum(s["edwards"] or 0 for s in ses), sum(tss_values) if tss_values else None, mono, strain,
                 *(end_load[1:] if end_load else (None, None, None)),
                 _mean([h["resting_hr"] for h in health]), _mean([h["hrv_sdnn_ms"] for h in health]),
                 _mean([h["hrv_rmssd_ms"] for h in health]), _mean([h["sleep_s"] for h in health]),
                 _mean([h["steps"] for h in health]),
                 sum(1 for h in health if any(h[f] is not None for f in HEALTH_FIELDS)), gdays,
                 *((None,) * 7 if not gs else (gs["mean"], gs["cv"], gs["tir_70_180"], gs["titr_70_140"],
                                              gs["tbr_70"], gs["tbr_54"], gs["tar_180"])),
                 gs["coverage"] if gs else None, gmi(gs["mean"], gdays, gs["coverage"]) if gs else None,
                 json.dumps(by_sport, sort_keys=True), json.dumps(best, sort_keys=True),
                 PERIOD_ALGORITHM, params_hash, computed_at))
            n += 1
        counts[f"{kind}s"] = n
    return counts


# Personal baselines from Apple Watch data (separate series; never pooled with intervals.icu)
HK_BASELINES = (("restingHR", "resting_hr"), ("hrvSDNN", "hrv_sdnn_ms"), ("sleepSecs", "sleep_s"))
HK_BASELINE_SOURCE = "healthkit_apple"


def build_healthkit_baselines(connection: sqlite3.Connection, daily: dict[date, dict], computed_at: str) -> dict:
    params = {"window": 28, "recent": 7, "min_baseline": 14, "min_recent": 4, "algorithm": BASELINE_ALGORITHM}
    params_hash = _hash(params)
    connection.execute("DELETE FROM derived_daily_baseline WHERE source_system=?", (HK_BASELINE_SOURCE,))
    out = {}
    for metric, field in HK_BASELINES:
        series = {d: r[field] for d, r in daily.items() if r.get(field) is not None
                  and str(r["sources"].get(field, "")).startswith("healthkit:com.apple.health")}
        rows = robust_baseline(series, **{k: v for k, v in params.items() if k != "algorithm"})
        connection.executemany(
            "INSERT OR REPLACE INTO derived_daily_baseline VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            [(metric, HK_BASELINE_SOURCE, r["date"].isoformat(), r["value"], r["rolling7_mean_ln"], r["baseline_median_ln"],
              r["baseline_mad_ln"], r["baseline_n"], r["recent_n"], r["z7"], r["state"], BASELINE_ALGORITHM, params_hash,
              computed_at) for r in rows])
        out[metric] = sum(r["state"] != "insufficient_data" for r in rows)
    return out


def candidate_parameters(connection, load_params):
    profile = {}
    try:
        for key, value in connection.execute("SELECT key, value FROM athlete_profile ORDER BY id"):
            profile[key] = value
    except sqlite3.OperationalError:
        pass
    sex = load_params.get("sex") or profile.get("sex")
    override = load_params.get("trimp_k_override")
    if override is None:
        override = profile.get("trimp_k_override", profile.get("trimp_k"))
    try:
        override = float(override) if override is not None else None
        if override is not None and (not math.isfinite(override) or override <= 0):
            override = None
    except (TypeError, ValueError):
        override = None
    params = {k: load_params.get(k) for k in ("hr_rest", "hr_max", "k")}
    return params, {**params, "sex": sex, "trimp_k_override": override}


def healthkit_candidate_rows(connection, sessions, params, candidate_params, today, default_tz="Asia/Singapore"):
    from .hk_workouts import healthkit_extra_sessions
    from .load import trimp_coefficient


    extras = healthkit_extra_sessions(connection, sessions, today, default_tz)
    hk_sports = {13: "ride", 20: "strength", 24: "hike", 37: "run", 46: "swim", 50: "strength", 52: "walk"}
    k = trimp_coefficient(candidate_params["sex"], candidate_params["trimp_k_override"])
    rows = []
    for activity in extras:
        day = activity["date_local"]
        kind = activity["activity_type"].removeprefix("hk_")
        sport = hk_sports.get(int(kind) if kind.isdecimal() else -1, "other")
        zones = confirmed_zone_parameters(connection, date.fromisoformat(day), sport)
        rest = zones["hr_rest"] if zones["hr_rest"] is not None else params["hr_rest"]
        peak = zones["hr_max"] if zones["hr_max"] is not None else params["hr_max"]
        avg = _num(activity["average_hr_bpm"], 31, 240)
        trimp = banister_trimp(activity["duration_s"], avg, rest, peak, k)
        rows.append((day, sport, None, trimp, 0))
    return rows


def rebuild_candidates(connection, sessions, load_params, today, computed_at, default_tz="Asia/Singapore"):
    from .durability import rebuild_durability

    params, candidate_params = candidate_parameters(connection, load_params)
    rows = healthkit_candidate_rows(connection, sessions, params, candidate_params, today, default_tz)
    # Begin before DDL as sqlite3 doesn't implicitly open transactions for DDL.
    with connection:
        connection.execute("SAVEPOINT phh_candidate_rebuild")
        ensure_tables(connection, legacy=False)
        update_session_features(connection, sessions, params, computed_at, candidate_params, candidate_mode="candidate")
        load = build_candidate_daily(connection, today, computed_at, extra_rows=rows)
        load["healthkit_only_sessions"] = len(rows)
        durability = rebuild_durability(connection, sessions, today)
        connection.execute("INSERT INTO derived_runs(job, computed_at, params_json, summary_json) VALUES (?,?,?,?)",
                           ("analytics_candidate", computed_at, json.dumps(candidate_params), json.dumps(load)))
        connection.execute("RELEASE phh_candidate_rebuild")
    return load, durability


def compute_l2(connection: sqlite3.Connection, load_params: dict, today: date | None = None,
               default_tz: str = "Asia/Singapore", *, enable_candidates: bool = False) -> dict[str, Any]:
    today = today or datetime.now(timezone.utc).date()
    computed_at = datetime.now(timezone.utc).isoformat()
    params = {k: load_params.get(k) for k in ("hr_rest", "hr_max", "k")}
    sessions = [s for s in canonical_activities(connection) if s["date_local"]
                and date.fromisoformat(s["date_local"]) <= today]
    connection.row_factory = None
    with connection:
        ensure_tables(connection, candidates=False)
        session_stats = update_session_features(connection, sessions, params, computed_at, candidate_mode="legacy")
        daily, glucose_days, daily_stats = build_daily(connection, today, default_tz, computed_at)
        daily_stats["healthkit_baselines_assessed"] = build_healthkit_baselines(connection, daily, computed_at)
        period_stats = build_periods(connection, daily, glucose_days, today, computed_at)
        score_stats = build_scores(connection, today, computed_at)
        summary = {"sessions": session_stats,
                   "daily": daily_stats, "periods": period_stats, "scores": score_stats}
        connection.execute("INSERT INTO derived_runs(job, computed_at, params_json, summary_json) VALUES (?,?,?,?)",
                           ("l2", computed_at, json.dumps({"session": params, "default_tz": default_tz,
                                                            "algorithms": [SESSION_ALGORITHM, DAILY_ALGORITHM, PERIOD_ALGORITHM]}, sort_keys=True),
                            json.dumps(summary, sort_keys=True)))
    if enable_candidates:
        try:
            summary["candidate_load"], summary["durability"] = rebuild_candidates(
                connection, sessions, load_params, today, computed_at, default_tz)
        except Exception as error:
            summary.pop("candidate_load", None)
            summary.pop("durability", None)
            summary["candidate_error"] = type(error).__name__
    return summary

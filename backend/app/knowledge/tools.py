"""Whitelisted tools the AI may call. Read tools return aggregates from L2 / L3 only
(never raw samples, streams, GPS, start times, device or activity names). Write tools
write only L3 tables. Every argument is validated against the tool's schema before use.
"""
from __future__ import annotations

import json
import re
import sqlite3
from dataclasses import dataclass
from datetime import date, timedelta
from typing import Any, Callable

from ..coach.context import build_context
from ..hubanalytics.features import DAILY_ALGORITHM
from ..hubanalytics.scores import read_score_rows
from .store import ANNOTATION_KINDS, PROFILE_KEYS, current_profile

SPORTS = ("ride", "run", "swim", "walk", "row", "strength", "other", "unknown")
BASELINE_METRICS = ("restingHR", "hrvSDNN", "sleepSecs")
DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")


class ToolError(Exception):
    """Reported back to the model as the tool result; never raised to the caller."""


@dataclass
class ToolContext:
    today: date
    run_id: int | None


@dataclass
class Tool:
    name: str
    description: str
    parameters: dict
    kind: str  # "read" | "write"
    fn: Callable[[sqlite3.Connection, dict, ToolContext], Any]

    def spec(self) -> dict:
        return {"type": "function", "function": {"name": self.name, "description": self.description,
                                                 "parameters": self.parameters}}


def _schema(properties: dict, required: tuple = ()) -> dict:
    return {"type": "object", "properties": properties, "required": list(required), "additionalProperties": False}


def validate(schema: dict, args: Any) -> dict:
    if not isinstance(args, dict):
        raise ToolError("arguments_must_be_object")
    props = schema["properties"]
    unknown = set(args) - set(props)
    if unknown:
        raise ToolError("unknown_argument:" + ",".join(sorted(unknown))[:80])
    for name in schema.get("required", []):
        if name not in args:
            raise ToolError(f"missing_argument:{name}")
    out = {}
    for name, value in args.items():
        spec = props[name]
        kind = spec["type"]
        if kind == "integer":
            if isinstance(value, bool) or not isinstance(value, int):
                if isinstance(value, float) and value.is_integer():
                    value = int(value)
                else:
                    raise ToolError(f"{name}:must_be_integer")
            if not spec.get("minimum", value) <= value <= spec.get("maximum", value):
                raise ToolError(f"{name}:out_of_range")
        elif kind == "string":
            if not isinstance(value, str):
                raise ToolError(f"{name}:must_be_string")
            value = value.strip()
            if "enum" in spec and value not in spec["enum"]:
                raise ToolError(f"{name}:not_allowed")
            if len(value) > spec.get("maxLength", 10_000) or len(value) < spec.get("minLength", 0):
                raise ToolError(f"{name}:bad_length")
            if spec.get("format") == "date":
                if not DATE_RE.match(value):
                    raise ToolError(f"{name}:must_be_YYYY-MM-DD")
                try:
                    date.fromisoformat(value)
                except ValueError:
                    raise ToolError(f"{name}:invalid_date") from None
        elif kind == "boolean":
            if not isinstance(value, bool):
                raise ToolError(f"{name}:must_be_boolean")
        out[name] = value
    return out


def _r(value: Any, digits: int = 1) -> Any:
    return round(value, digits) if isinstance(value, float) else value


def _compact(row: dict) -> dict:
    return {k: v for k, v in row.items() if v is not None and v != {} and v != []}


def _since(ctx: ToolContext, days: int) -> str:
    return (ctx.today - timedelta(days=days - 1)).isoformat()


def _query(connection: sqlite3.Connection, sql: str, args: tuple = ()) -> list[dict]:
    try:
        cursor = connection.execute(sql, args)
    except sqlite3.OperationalError:
        return []
    names = [d[0] for d in cursor.description]
    return [dict(zip(names, r)) for r in cursor.fetchall()]


# --- read tools -------------------------------------------------------------------------

def get_overview(connection, args, ctx):
    # Interactive chat is not the P3 daily coach; do not expand its data disclosure.
    context = build_context(connection, today=ctx.today, include_training=False)
    active = _query(connection, "SELECT COUNT(*) AS n FROM knowledge_annotations WHERE status='active' AND date_end >= ?",
                    (_since(ctx, 14),))
    return {"as_of": ctx.today.isoformat(), "blocks": context["blocks"],
            "annotations_last_14_days": active[0]["n"] if active else 0,
            "profile_keys": sorted(current_profile(connection)) if _has(connection, "athlete_profile") else []}


def get_scores(connection, args, ctx):
    fields = ("date_local", "score", "value", "coverage", "components_json", "missing_json", "reason", "algorithm_version", "evidence_level")
    rows = [dict(zip(fields, row)) for row in read_score_rows(connection, _since(ctx, args.get("days", 7)), ctx.today.isoformat())]
    days: dict[str, dict] = {}
    for r in rows:
        days.setdefault(r["date_local"], {"date": r["date_local"]})[r["score"]] = _compact({
            "value": r["value"], "coverage": r["coverage"], "reason": r["reason"], "missing": json.loads(r["missing_json"]),
            "algorithm_version": r["algorithm_version"], "evidence_level": r["evidence_level"],
            "components": [{k: c.get(k) for k in ("name", "value", "baseline", "z", "sub_score", "points", "from_previous_day", "window_end", "window_count", "baseline_count", "log_mean", "log_baseline_median", "display_only", "hrv_cv7_definition") if c.get(k) is not None}
                           for c in json.loads(r["components_json"])]})
    versions = {r["algorithm_version"] for r in rows}
    return {"algorithm": next(iter(versions)) if len(versions) == 1 else "mixed" if versions else None,
            "evidence_level": "custom_unvalidated",
            "note": "Custom scores (recovery 0-100, sleep 0-100, load 0-21); not Garmin/WHOOP values. Use each score's algorithm_version; HRV CV is display-only.",
            "days": list(days.values())}


def _has(connection, table: str) -> bool:
    return bool(connection.execute("SELECT 1 FROM sqlite_master WHERE name=?", (table,)).fetchone())


DAILY_FIELDS = ("date_local", "sessions", "trimp", "ctl", "atl", "tsb", "resting_hr", "sleeping_hr", "hrv_sdnn_ms",
                "hrv_rmssd_ms", "sleep_s", "sleep_deep_s", "sleep_rem_s", "sleep_score", "steps", "active_kcal",
                "spo2_pct", "respiration_rpm", "vo2max", "weight_kg", "glucose_mean", "glucose_cv", "tir_70_180",
                "titr_70_140", "tbr_70", "tbr_54", "tar_180", "glucose_coverage", "sleeping_hr_min", "sleep_onset_min",
                "sleep_offset_min", "sleep_waso_s", "sleep_efficiency", "sleep_sri", "sources_json")


def get_daily_health(connection, args, ctx):
    days = args.get("days", 14)
    rows = _query(connection, f"SELECT {', '.join(DAILY_FIELDS)} FROM derived_daily_health WHERE date_local BETWEEN ? AND ?"
                              " ORDER BY date_local", (_since(ctx, days), ctx.today.isoformat()))
    items = []
    for row in rows:
        row["sources"] = json.loads(row.pop("sources_json") or "{}")
        for field in ("sleep_s", "sleep_deep_s", "sleep_rem_s"):        # hours read better than seconds
            value = row.pop(field)
            row[field[:-2] + "_h"] = None if value is None else round(value / 3600, 2)
        row["sources"] = {(k[:-2] + "_h" if k in ("sleep_s", "sleep_deep_s", "sleep_rem_s") else k): v
                          for k, v in row["sources"].items()}
        items.append(_compact({k: _r(v) for k, v in row.items()}))
    return {"algorithm": DAILY_ALGORITHM, "days_requested": days, "days_with_data": len(items), "items": items,
            "note": "all health values come from Apple Watch / iPhone raw data (intervals.icu is not used for daily health); sleep_onset_min / sleep_offset_min are minutes from local midnight of the wake day (negative = the evening before), sleep_waso_s seconds awake inside the main sleep episode, sleep_efficiency asleep / in bed (0-1), sleep_sri Sleep Regularity Index over 7 nights (0-100, higher = more regular); sleep_* in hours (counted to the wake-up day); glucose in mg/dL, ranges in % of readings; sources name the data origin; sources.glucose_flags first_24h_after_sensor_start means the CGM sensor was new and readings (especially lows) may be biased"}


def get_sessions(connection, args, ctx):
    days, limit = args.get("days", 28), args.get("limit", 15)
    sql = ("SELECT date_local, sport, duration_s, distance_m, elevation_gain_m, avg_hr, max_hr, trimp_banister,"
           " edwards_trimp, zone_s_json, avg_power_w, np_w, mmp_json, efficiency_factor, ef_basis, decoupling_pct,"
           " intensity_factor, tss FROM derived_session_features WHERE date_local BETWEEN ? AND ?")
    params: list[Any] = [_since(ctx, days), ctx.today.isoformat()]
    if args.get("sport"):
        sql += " AND sport = ?"
        params.append(args["sport"])
    rows = _query(connection, sql + " ORDER BY date_local DESC LIMIT ?", (*params, limit))
    items = []
    for r in rows:
        zones = json.loads(r["zone_s_json"]) if r["zone_s_json"] else None
        mmp = json.loads(r["mmp_json"]) if r["mmp_json"] else {}
        items.append(_compact({
            "date": r["date_local"], "sport": r["sport"],
            "minutes": _r((r["duration_s"] or 0) / 60, 0), "km": _r((r["distance_m"] or 0) / 1000, 1) or None,
            "elevation_m": _r(r["elevation_gain_m"], 0), "avg_hr": _r(r["avg_hr"], 0), "max_hr": _r(r["max_hr"], 0),
            "trimp": _r(r["trimp_banister"], 0), "edwards_trimp": _r(r["edwards_trimp"], 0),
            "hr_zone_minutes_z0_z5": [round(z / 60) for z in zones] if zones else None,
            "avg_power_w": _r(r["avg_power_w"], 0), "np_w": _r(r["np_w"], 0),
            "best_power_w": {k: round(v) for k, v in mmp.items() if v is not None},
            "efficiency_factor": _r(r["efficiency_factor"], 2), "ef_basis": r["ef_basis"],
            "decoupling_pct": _r(r["decoupling_pct"], 1), "if": _r(r["intensity_factor"], 2), "tss": _r(r["tss"], 0)}))
    return {"algorithm": "session-features-v1", "items": list(reversed(items)),
            "note": "zones are % of HRmax (Edwards); TRIMP is heart-rate based; IF/TSS only when an FTP is set"}


PERIOD_FIELDS = ("period_start", "period_end", "complete", "days_elapsed", "sessions", "duration_s", "distance_m",
                 "elevation_gain_m", "trimp", "edwards_trimp", "tss", "monotony", "strain", "ctl_end", "atl_end",
                 "tsb_end", "resting_hr_mean", "hrv_sdnn_mean", "hrv_rmssd_mean", "sleep_s_mean", "steps_mean",
                 "glucose_days", "glucose_mean", "glucose_cv", "tir_70_180", "tbr_70", "tar_180", "glucose_coverage",
                 "gmi", "by_sport_json", "mmp_json")


def get_periods(connection, args, ctx):
    period, limit = args.get("period", "week"), args.get("limit", 8)
    rows = _query(connection, f"SELECT {', '.join(PERIOD_FIELDS)} FROM derived_period_summary WHERE period_type=?"
                              " AND period_start <= ? ORDER BY period_start DESC LIMIT ?", (period, ctx.today.isoformat(), limit))
    items = []
    for r in rows:
        by_sport = json.loads(r.pop("by_sport_json") or "{}")
        mmp = json.loads(r.pop("mmp_json") or "{}")
        r["complete"] = bool(r["complete"])
        r["hours"] = _r((r.pop("duration_s") or 0) / 3600, 1)
        sleep_mean = r.pop("sleep_s_mean")
        r["sleep_h_mean"] = None if sleep_mean is None else round(sleep_mean / 3600, 2)
        r["km"] = _r((r.pop("distance_m") or 0) / 1000, 0)
        r["by_sport"] = {s: {"sessions": v["sessions"], "hours": round(v["duration_s"] / 3600, 1),
                             "trimp": round(v["trimp"])} for s, v in by_sport.items()}
        r["best_power_w"] = {k: round(v) for k, v in mmp.items() if v is not None}
        items.append(_compact({k: _r(v) for k, v in r.items()}))
    return {"algorithm": "period-summary-v1", "period": period, "items": list(reversed(items)),
            "note": "monotony/strain (Foster) only for complete weeks; GMI only with >= 14 days and >= 70 % coverage"}


def get_baseline(connection, args, ctx):
    metric, days = args["metric"], args.get("days", 28)
    rows = _query(connection, "SELECT date_local, value, state, z7, baseline_n FROM derived_daily_baseline"
                              " WHERE metric=? AND source_system=(SELECT source_system FROM derived_daily_baseline WHERE metric=? ORDER BY source_system='healthkit_apple' DESC LIMIT 1) AND date_local BETWEEN ? AND ? ORDER BY date_local",
                  (metric, metric, _since(ctx, days), ctx.today.isoformat()))
    return {"algorithm": "ln-median-mad-7v28-v1", "metric": metric,
            "items": [_compact({"date": r["date_local"], "value": _r(r["value"]), "position": r["state"],
                                "z7": _r(r["z7"], 1)}) for r in rows],
            "note": "position is relative to the personal 28-day band ending 7 days earlier; not good or bad"}


def get_power_records(connection, args, ctx):
    out = {}
    for label, since in (("all_time", "0000-00-00"), ("last_90_days", _since(ctx, 90)), ("last_28_days", _since(ctx, 28))):
        best: dict[str, tuple[float, str]] = {}
        for r in _query(connection, "SELECT date_local, mmp_json FROM derived_session_features"
                                    " WHERE mmp_json IS NOT NULL AND date_local BETWEEN ? AND ?", (since, ctx.today.isoformat())):
            for w, v in json.loads(r["mmp_json"]).items():
                if v is not None and v > best.get(w, (-1, ""))[0]:
                    best[w] = (v, r["date_local"])
        out[label] = {f"{w}s": {"watts": round(v), "date": d} for w, (v, d) in sorted(best.items(), key=lambda x: int(x[0]))}
    from ..hubanalytics.power import ftp_estimates
    return {"algorithm": "session-features-v1", "records": out, "ftp_estimates": ftp_estimates(connection, ctx.today)}


def get_glucose_patterns(connection, args, ctx):
    from ..hubanalytics.glucose import glucose_patterns
    return glucose_patterns(connection, ctx.today, args.get("days", 14))


def get_annotations(connection, args, ctx):
    days = args.get("days", 90)
    rows = _query(connection, "SELECT id, date_start, date_end, kind, text, author, status FROM knowledge_annotations"
                              " WHERE date_end >= ? AND (status='active' OR ?) ORDER BY date_start",
                  (_since(ctx, days), 1 if args.get("include_retracted") else 0))
    return {"items": rows}


def get_profile(connection, args, ctx):
    return {"profile": current_profile(connection) if _has(connection, "athlete_profile") else {}}


def get_insights(connection, args, ctx):
    rows = _query(connection, "SELECT id, topic, text, evidence, created_at FROM knowledge_insights WHERE status='active'"
                              " ORDER BY id DESC LIMIT ?", (args.get("limit", 10),))
    return {"items": rows}


# --- write tools (L3 only) --------------------------------------------------------------

def add_annotation(connection, args, ctx):
    start = date.fromisoformat(args["date_start"])
    end = date.fromisoformat(args.get("date_end", args["date_start"]))
    if end < start:
        raise ToolError("date_end_before_date_start")
    if start < ctx.today - timedelta(days=730) or end > ctx.today + timedelta(days=60):
        raise ToolError("date_out_of_window")
    existing = connection.execute(
        "SELECT id FROM knowledge_annotations WHERE status='active' AND kind=? AND date_start=? AND date_end=? AND text=?",
        (args["kind"], start.isoformat(), end.isoformat(), args["text"])).fetchone()
    if existing:
        return {"id": existing[0], "duplicate": True}
    with connection:
        cur = connection.execute(
            "INSERT INTO knowledge_annotations(date_start, date_end, kind, text, evidence, author, run_id) VALUES (?,?,?,?,?,?,?)",
            (start.isoformat(), end.isoformat(), args["kind"], args["text"], args["evidence"], "ai", ctx.run_id))
    return {"id": cur.lastrowid, "written": True}


def set_profile(connection, args, ctx):
    current = current_profile(connection).get(args["key"])
    if current and current["value"] == args["value"]:
        return {"key": args["key"], "unchanged": True}
    with connection:
        cur = connection.execute("INSERT INTO athlete_profile(key, value, reason, author, run_id) VALUES (?,?,?,?,?)",
                                 (args["key"], args["value"], args["reason"], "ai", ctx.run_id))
    return {"id": cur.lastrowid, "written": True, "previous": current["value"] if current else None}


def add_insight(connection, args, ctx):
    with connection:
        cur = connection.execute("INSERT INTO knowledge_insights(topic, text, evidence, run_id) VALUES (?,?,?,?)",
                                 (args["topic"], args["text"], args["evidence"], ctx.run_id))
    return {"id": cur.lastrowid, "written": True}


def _int(minimum: int, maximum: int, description: str) -> dict:
    return {"type": "integer", "minimum": minimum, "maximum": maximum, "description": description}


def _str(max_length: int, description: str, **extra) -> dict:
    return {"type": "string", "maxLength": max_length, "minLength": 1, "description": description, **extra}


TOOLS: dict[str, Tool] = {t.name: t for t in [
    Tool("get_overview", "Current training load (CTL/ATL/TSB, last 4 weeks), recent session counts, personal baseline positions and data coverage. Call this first.",
         _schema({}), "read", get_overview),
    Tool("get_daily_health", "Per-day health summary: resting HR, HRV, sleep, steps, SpO2, respiration, VO2max, weight, glucose distribution, daily load, with data sources.",
         _schema({"days": _int(1, 90, "how many days back from today, default 14")}), "read", get_daily_health),
    Tool("get_sessions", "Per-session features: duration, distance, HR, HR-zone minutes, TRIMP, NP, best power, efficiency factor, decoupling, IF/TSS.",
         _schema({"days": _int(1, 90, "default 28"), "sport": {"type": "string", "enum": list(SPORTS)},
                  "limit": _int(1, 30, "max sessions, default 15")}), "read", get_sessions),
    Tool("get_periods", "Weekly (Monday start) or monthly summaries: volume, load, monotony/strain, CTL at period end, health means, glucose, best power.",
         _schema({"period": {"type": "string", "enum": ["week", "month"]}, "limit": _int(1, 26, "default 8")}), "read", get_periods),
    Tool("get_baseline", "Daily position of a recovery metric versus the personal baseline band.",
         _schema({"metric": {"type": "string", "enum": list(BASELINE_METRICS)}, "days": _int(1, 90, "default 28")}, ("metric",)),
         "read", get_baseline),
    Tool("get_scores", "Daily recovery (0-100), sleep (0-100) and load (0-21) scores with their algorithm version and components (value, personal baseline, z, points). Custom and unvalidated.",
         _schema({"days": _int(1, 30, "default 7")}), "read", get_scores),
    Tool("get_power_records", "Best mean power for 5 s, 1, 5 and 20 min (all time, last 90 / 28 days, with dates) and FTP estimates (95 % of 20 min, critical power) next to intervals.icu eFTP / FTP.",
         _schema({}), "read", get_power_records),
    Tool("get_glucose_patterns", "CGM patterns: hourly glucose profile (AGP percentiles), night-time (00-06) glucose per night, and glucose before / during / after each ride or run. Descriptive only.",
         _schema({"days": _int(7, 30, "default 14")}), "read", get_glucose_patterns),
    Tool("get_annotations", "Dated events recorded earlier (illness, travel, injury, ...).",
         _schema({"days": _int(1, 730, "default 90"), "include_retracted": {"type": "boolean"}}), "read", get_annotations),
    Tool("get_profile", "Long-term athlete profile: goals, target events, availability, constraints, preferences.",
         _schema({}), "read", get_profile),
    Tool("get_insights", "Durable findings recorded in earlier runs.",
         _schema({"limit": _int(1, 20, "default 10")}), "read", get_insights),
    Tool("add_annotation", "Record a dated event the USER stated (e.g. a cold, travel, a race) so later analysis can explain the data. Never record a diagnosis you inferred.",
         _schema({"date_start": _str(10, "YYYY-MM-DD", format="date"), "date_end": _str(10, "YYYY-MM-DD, default = date_start", format="date"),
                  "kind": {"type": "string", "enum": list(ANNOTATION_KINDS)}, "text": _str(300, "short description"),
                  "evidence": _str(300, "what the user said, quoted or paraphrased")},
                 ("date_start", "kind", "text", "evidence")), "write", add_annotation),
    Tool("set_profile", "Update one long-term profile entry from what the USER stated (goal, target event, weekly availability, ...).",
         _schema({"key": {"type": "string", "enum": list(PROFILE_KEYS)}, "value": _str(400, "new value"),
                  "reason": _str(300, "what the user said")}, ("key", "value", "reason")), "write", set_profile),
    Tool("add_insight", "Record a durable finding supported by at least 4 weeks of data (state the numbers and dates in evidence). Not for one-off observations.",
         _schema({"topic": _str(60, "short topic"), "text": _str(500, "the finding"), "evidence": _str(400, "numbers, dates, tools used")},
                 ("topic", "text", "evidence")), "write", add_insight),
]}

READ_TOOLS = [n for n, t in TOOLS.items() if t.kind == "read"]
WRITE_TOOLS = [n for n, t in TOOLS.items() if t.kind == "write"]

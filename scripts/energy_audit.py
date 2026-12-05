#!/usr/bin/env python3
"""P1 aggregate-only audit of a private, completed SQLite backup (not the live DB).

Run from the PHH project: PYTHONPATH=backend python scripts/energy_audit.py --db SNAPSHOT --end YYYY-MM-DD
Use the last completed Hong Kong calendar day as --end; the next day can supply a check-in if present.
"""
from __future__ import annotations

import argparse
import json
import math
import sqlite3
from collections import Counter
from contextlib import closing
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from statistics import median

from app.hubanalytics import energy, scores


def pearson(xs: list[float], ys: list[float]) -> float | None:
    if len(xs) < 3 or len(xs) != len(ys):
        return None
    mx, my = sum(xs) / len(xs), sum(ys) / len(ys)
    sx = sum((x - mx) ** 2 for x in xs) ** .5
    sy = sum((y - my) ** 2 for y in ys) ** .5
    return None if not sx or not sy else round(sum((x - mx) * (y - my) for x, y in zip(xs, ys)) / (sx * sy), 4)


def _copy_score_inputs(source: sqlite3.Connection, memory: sqlite3.Connection, start: date, end: date) -> None:
    have = {r[1] for r in source.execute("PRAGMA table_info(derived_daily_health)")}
    columns = [k for k in scores.HEALTH_COLUMNS if k in have]
    if "date_local" not in columns:
        raise ValueError("derived_daily_health.date_local_missing")
    cols = ",".join(columns)
    memory.execute(f"CREATE TABLE derived_daily_health ({cols})")
    memory.executemany(f"INSERT INTO derived_daily_health VALUES ({','.join('?' for _ in columns)})", source.execute(
        f"SELECT {cols} FROM derived_daily_health WHERE date_local BETWEEN ? AND ?",
        ((start - timedelta(days=180)).isoformat(), end.isoformat())))


def _stats(values: list[int | float]) -> dict:
    return {"min": min(values), "median": median(values), "max": max(values)}


def _summarize_density(rows: list[dict]) -> dict:
    summary = {}
    for key in energy.SIGNALS.values():
        inputs = [r["coverage"]["raw_density"][key] for r in rows]
        metrics = {"samples_per_day": _stats([row["samples"] for row in inputs]),
                   "days_with_samples": sum(row["samples"] > 0 for row in inputs), "kind": inputs[0]["kind"]}
        for band, minutes in (("quarter", 15), ("hour", 60)):
            metrics[band] = {"coverage": _stats([row[band]["ratio"] for row in inputs]),
                             "longest_empty_minutes": _stats([row[band]["longest_empty_bins"] * minutes for row in inputs])}
        summary[key] = metrics
    return summary


def _compare(rows: list[dict], values: dict[str, float], *, next_day: bool, complete: bool = False) -> dict:
    pairs = []
    missing = Counter()
    for row in rows:
        day = row["date_local"]
        key = (date.fromisoformat(day) + timedelta(days=1)).isoformat() if next_day else day
        target = values.get(key)
        usable_target = target is not None and math.isfinite(target)
        wake = row["wake_value"]
        usable_wake = wake is not None and row["wake_at"] is not None
        if complete:
            usable_wake = usable_wake and not row["wake_missing"]
        if not usable_target or not usable_wake:
            missing["both" if not usable_target and not usable_wake else "target_only" if not usable_target else "wake_only"] += 1
            continue
        pairs.append((wake, target))
    r = pearson([x for x, _ in pairs], [y for _, y in pairs])
    return {"n": len(pairs), "pearson_r": r, "missing": dict.fromkeys(("both", "target_only", "wake_only"), 0) | dict(missing),
            "status": "estimated" if r is not None else "fewer_than_three_pairs" if len(pairs) < 3 else "zero_variance"}


def audit(path: Path, end: date, days: int = 30) -> dict:
    if days < 1:
        raise ValueError("days must be positive")
    uri = path.resolve().as_uri() + "?mode=ro&immutable=1"
    start = end - timedelta(days=days - 1)
    with closing(sqlite3.connect(uri, uri=True)) as source, closing(sqlite3.connect(":memory:")) as memory:
        source.execute("PRAGMA query_only=ON")
        if "healthkit_raw_complete_snapshots" not in energy._tables(source):
            raise ValueError("healthkit_complete_snapshot_view_missing")
        _copy_score_inputs(source, memory, start, end)
        replay = scores.build_scores(memory, end, datetime.now(timezone.utc).isoformat(), days=days)
        rows = list(energy.build_days(source, start, end, score_connection=memory))
        recovery = dict(memory.execute("SELECT date_local,value FROM derived_scores_v2 WHERE score='recovery'"))
        has_checkins = "subjective_checkin" in energy._tables(source)
        checkins = dict(source.execute("SELECT date_local,feel FROM subjective_checkin WHERE date_local BETWEEN ? AND ?",
                                       ((start + timedelta(days=1)).isoformat(), (end + timedelta(days=1)).isoformat()))) if has_checkins else {}
    quarter = sum(r["step_min"] == 15 for r in rows)
    sparse = sum(r["step_min"] == 60 and "heart_rate_sparse" in r["missing_reasons"] for r in rows)
    residuals = [abs(r["current_value"] - (r["initial_value"] + sum(r["recharge"].values())
                     - sum(r["depletion"].values()) + r["clipping_adjustment"] + r["wake_anchor_adjustment"]))
                 for r in rows if r["current_value"] is not None]
    return {
        "window": {"start": start.isoformat(), "end": end.isoformat(), "timezone": energy.DEFAULT_TZ, "days": days},
        "algorithm_version": energy.ALGORITHM_VERSION, "evidence_level": energy.EVIDENCE_LEVEL,
        "density_criteria": {"threshold": energy.DENSITY_THRESHOLD, "quarter_min_slots": energy.MIN_QUARTER_SLOTS,
                             "hour_min_slots": energy.MIN_HOUR_SLOTS},
        "density": {"quarter_selected": quarter, "hour_selected": days - quarter, "hour_below_threshold": sparse,
                    "signals": _summarize_density(rows)},
        "hydration": {"days_with_series": sum(bool(r["series"]) for r in rows), "coverage": _stats([r["coverage"]["ratio"] for r in rows]),
                      "days_with_timestamped_wake": sum(r["wake_at"] is not None for r in rows),
                      "days_with_all_wake_inputs_and_clock": sum(not r["wake_missing"] and r["wake_at"] is not None for r in rows),
                      "days_with_exercise_depletion": sum(r["depletion"]["exercise"] > 0 for r in rows),
                      "days_with_sleep_recharge": sum(r["recharge"]["sleep"] > 0 for r in rows),
                      "days_with_stress_depletion": sum(r["depletion"]["stress"] > 0 for r in rows),
                      "max_ledger_rounding_residual": round(max(residuals), 4) if residuals else None,
                      "missing_reasons_days": dict(Counter(m for r in rows for m in r["missing_reasons"]))},
        "comparison": {"recovery_source": "scores.build_scores v2 replay in memory from persisted daily inputs", "score_replay": replay,
                       "wake_vs_same_day_recovery": _compare(rows, recovery, next_day=False),
                       "complete_wake_vs_same_day_recovery": _compare(rows, recovery, next_day=False, complete=True),
                       "wake_vs_next_day_checkin": _compare(rows, checkins, next_day=True), "checkin_table_present": has_checkins,
                       "interpretation": "descriptive retrospective pairing; recovery is a wake-model input, not an independent validation target"},
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", type=Path, required=True)
    parser.add_argument("--end", type=date.fromisoformat, required=True)
    args = parser.parse_args()
    print(json.dumps(audit(args.db, args.end), sort_keys=True, allow_nan=False, indent=2))


if __name__ == "__main__":
    main()

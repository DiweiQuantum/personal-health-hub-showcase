#!/usr/bin/env python3
"""Aggregate-only replay of ride fueling and body alerts on an ISOLATED COPY of the hub database.

The source is opened read-only and copied with the sqlite backup API into a private temporary directory,
which is removed on exit. Only counts are printed: no dates, values, names or locations.
"""
from __future__ import annotations

import argparse
import json
import sqlite3
import sys
import tempfile
from collections import Counter
from datetime import date, timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "backend"))

from app.checkin import today_hkt  # noqa: E402
from app.hubanalytics import alerts  # noqa: E402
from app.hubanalytics.fueling import default_meals_path, fueling_summary  # noqa: E402


def audit(connection: sqlite3.Connection, today: date, days: int, meals: Path | None) -> dict:
    alerts.build_alerts(connection, today, days)
    got = alerts.read_alerts(connection, today, days)
    items = got["items"]
    hit = [i for i in items if i["status"] in alerts.LEVEL_LABEL]
    alert_days = {date.fromisoformat(i["date"]) for i in hit}
    episodes = {alerts.episode_start(d, alert_days) for d in alert_days}
    training = dict(connection.execute("SELECT date_local, trimp FROM derived_daily_load").fetchall())
    try:
        feel = dict(connection.execute("SELECT date_local, feel FROM subjective_checkin").fetchall())
    except sqlite3.OperationalError:
        feel = {}

    def around(group: list[dict]) -> dict:
        prior, after, feels = [], [], []
        for i in group:
            d = date.fromisoformat(i["date"])
            prior.append(sum(training.get((d - timedelta(days=k)).isoformat(), 0) for k in (1, 2, 3)) / 3)
            after.append(training.get(d.isoformat(), 0))
            if i["date"] in feel:
                feels.append(feel[i["date"]])
        mean = lambda v: round(sum(v) / len(v), 1) if v else None  # noqa: E731
        return {"days": len(group), "mean_trimp_prior_3d": mean(prior), "mean_trimp_same_day": mean(after),
                "checkins": len(feels), "checkins_feel_le_2": sum(f <= 2 for f in feels)}

    missing = Counter(f"{k}:{v}" for i in items for k, v in i["missing"].items())
    flags = Counter(m["name"] for i in items for m in i["metrics"] if m["flagged"])
    evaluated = Counter(m["name"] for i in items for m in i["metrics"])
    fuel = fueling_summary(connection, today, 730, meals)
    rides = fuel["rides"]
    return {
        "alerts": {"window_days": days, "days_with_rows": len(items),
                   "status": Counter(i["status"] for i in items), "alert_days": len(hit), "episodes": len(episodes),
                   "flag_days_by_metric": flags, "evaluated_days_by_metric": evaluated, "missing": missing,
                   "alert_days_context": around(hit),
                   "other_days_context": around([i for i in items if i["status"] == "ok"])},
        "fueling": {"rides_730d": fuel["rides_total"], "rides_with_any_cgm": len(rides),
                    "rides_covered": fuel["rides_covered"],
                    "covered_sensor_start": sum(r["covered"] and r["sensor_start"] for r in rides),
                    "covered_with_pre_value": sum(r["covered"] and r["pre_value"] is not None for r in rides),
                    "covered_with_low": sum(bool(r["low_minutes"]) for r in rides if r["covered"]),
                    "fasting": Counter(r["fasting"]["state"] for r in rides if r["covered"]),
                    "groups": [{k: g[k] for k in ("duration_group", "intensity_group", "n", "assessed")}
                               for g in fuel["groups"]]},
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", required=True, type=Path)
    parser.add_argument("--days", type=int, default=180)
    parser.add_argument("--today", type=date.fromisoformat)
    parser.add_argument("--meals", type=Path)
    args = parser.parse_args()
    with tempfile.TemporaryDirectory(prefix="phh-fa-audit-") as tmp:
        source = sqlite3.connect(f"file:{args.db}?mode=ro", uri=True, timeout=30)
        copy = sqlite3.connect(Path(tmp) / "copy.sqlite3")
        try:
            source.backup(copy)
        finally:
            source.close()
        try:
            print(json.dumps(audit(copy, args.today or today_hkt(), args.days, args.meals or default_meals_path()),
                             indent=1, sort_keys=True))
        finally:
            copy.close()


if __name__ == "__main__":
    main()

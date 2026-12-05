"""Recompute the extra derived tables. Run each morning AFTER the analytics job (jobs.py), before the pushes.

Alerts, power bests, last week's review and unpushed training drafts. Sends nothing and calls no outside
service. Each step is independent; the exit code is 1 if any failed. Output is value-free.
"""
from __future__ import annotations

import argparse
import sqlite3
import sys
from datetime import date
from pathlib import Path


from app.checkin import today_hkt
from app.cli.retry import deadline, retry_locked
from app.hubanalytics import alerts, power_curve, training_plan, weekly_review
from app.hubanalytics.fueling import default_meals_path


def refresh(connection: sqlite3.Connection, today: date) -> dict[str, str]:
    steps = (
        ("alerts", lambda: alerts.build_alerts(connection, today)),
        ("power_bests", lambda: power_curve.build_power_bests(connection)),
        ("weekly_review", lambda: weekly_review.build_review(connection, weekly_review.last_full_week(today))),
        ("training_drafts", lambda: training_plan.save_drafts(connection, today)),   # after alerts: they brake
    )
    result = {}
    until = deadline()                          # one ten-minute lock budget for the whole job
    for name, step in steps:
        try:
            retry_locked(step, connection=connection, until=until)
            result[name] = "ok"
        except Exception as error:  # value-free: only the failure type is reported
            result[name] = f"failed:{type(error).__name__}"
    return result


def meals_state() -> str:
    """Whether this job can read the meal journal (a scheduled job has its own environment and file permissions)."""
    path = default_meals_path()
    if path is None:
        return "unset"
    try:
        with path.open("rb") as handle:
            handle.read(1)
    except OSError as error:
        return f"unreadable:{type(error).__name__}"
    return "readable"


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--db", required=True, type=Path)
    parser.add_argument("--today", type=date.fromisoformat)
    args = parser.parse_args()
    if not args.db.is_file():
        parser.error("database not found")
    connection = sqlite3.connect(args.db, timeout=30)
    try:
        result = refresh(connection, args.today or today_hkt())
    finally:
        connection.close()
    print(" ".join(f"{k}={v}" for k, v in result.items()), f"meals={meals_state()}")
    return 0 if all(v == "ok" for v in result.values()) else 1


if __name__ == "__main__":
    sys.exit(main())

"""Build last week's review and print it once (nothing on later runs). For a Monday model-free cron task.

Run after the Monday analytics job. --dry-run builds and prints without marking it sent.
"""
from __future__ import annotations

import argparse
import sqlite3
from datetime import date
from pathlib import Path


from app.checkin import today_hkt
from app.cli.outbox import write_message
from app.cli.retry import retry_locked
from app.hubanalytics import weekly_review as W


def run(db: Path, today: date, dry_run: bool = False, outbox: Path | None = None) -> str:
    if not db.is_file():
        raise SystemExit("database not found")
    connection = sqlite3.connect(db, timeout=30)
    try:
        week = W.last_full_week(today)
        text = W.build_review(connection, week)
        if dry_run:
            return text
        if outbox and W.unsent(connection, week):
            write_message(outbox, "weekly", today, text)
        return W.notify_once(connection, week)
    finally:
        connection.close()


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", required=True, type=Path)
    parser.add_argument("--today", type=date.fromisoformat)
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--outbox", type=Path, help="write the message file here instead of printing the text")
    args = parser.parse_args()
    today = args.today or today_hkt()
    text = retry_locked(lambda: run(args.db, today, args.dry_run, args.outbox))
    if text:
        print("message=written" if args.outbox and not args.dry_run else text)


if __name__ == "__main__":
    main()

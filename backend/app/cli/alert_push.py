"""Recompute body alerts and print the message of a NEW alert episode (nothing otherwise).

Meant for a model-free Hermes cron task that forwards non-empty stdout to the user's Telegram.
--dry-run prints without marking it as sent. Writes only derived_alerts / alert_notifications.
"""
from __future__ import annotations

import argparse
import sqlite3
from datetime import date
from pathlib import Path


from app.checkin import today_hkt
from app.cli.outbox import write_message
from app.cli.retry import retry_locked
from app.hubanalytics import alerts


def run(db: Path, today: date, dry_run: bool = False, outbox: Path | None = None) -> str:
    if not db.is_file():
        raise SystemExit("database not found")
    connection = sqlite3.connect(db, timeout=30)
    try:
        alerts.build_alerts(connection, today, days=60)
        message = alerts.pending_notification(connection, today)
        if not dry_run:
            if message:
                if outbox:
                    write_message(outbox, "alert", today, message["text"])
                alerts.mark_notified(connection, message)
            else:
                alerts.extend_episode(connection, today)
        return message["text"] if message else ""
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

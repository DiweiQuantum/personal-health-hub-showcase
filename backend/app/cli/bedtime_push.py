"""Print tonight's bedtime reminder when it is due (nothing otherwise). For a model-free cron task that
runs every few minutes in the evening; time and on/off come from the hub settings."""
from __future__ import annotations

import argparse
import sqlite3
from datetime import datetime, timezone
from pathlib import Path


from app.cli.outbox import write_message
from app.cli.retry import retry_locked
from app.hubanalytics.bedtime import HKT, pending_push


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", required=True, type=Path)
    parser.add_argument("--outbox", type=Path, help="write the message file here instead of printing the text")
    args = parser.parse_args()
    if not args.db.is_file():
        raise SystemExit("database not found")
    connection = sqlite3.connect(args.db, timeout=30)
    try:
        now = datetime.now(timezone.utc)
        deliver = None if not args.outbox else \
            lambda message: write_message(args.outbox, "bedtime", now.astimezone(HKT).date(), message)
        text = retry_locked(lambda: pending_push(connection, now, deliver), connection=connection)
    finally:
        connection.close()
    if text:
        print("message=written" if args.outbox else text)


if __name__ == "__main__":
    main()

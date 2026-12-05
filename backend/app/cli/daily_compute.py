"""Morning computation for the last 3 days only (health rows, scores, alerts, unpushed drafts).

Runs at 06:05, before refresh_extras. Not a full rebuild: see app.hubanalytics.recent. Output is value-free.
"""
from __future__ import annotations

import argparse
import sys
from datetime import date, timedelta
from pathlib import Path

from app.checkin import today_hkt
from app.cli.retry import retry_locked
from app.hubanalytics.recent import refresh_recent

DAYS = 3


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--db", required=True, type=Path)
    parser.add_argument("--today", type=date.fromisoformat)
    args = parser.parse_args()
    if not args.db.is_file():
        parser.error("database not found")
    today = args.today or today_hkt()
    try:
        result = retry_locked(lambda: refresh_recent(args.db, [today - timedelta(days=i) for i in range(DAYS)], today))
    except Exception as error:  # value-free: only the failure type is reported
        print(f"daily_compute=failed:{type(error).__name__}")
        return 1
    print("daily_compute=ok " + " ".join(f"{k}={v}" for k, v in result.items()))
    return 0


if __name__ == "__main__":
    sys.exit(main())

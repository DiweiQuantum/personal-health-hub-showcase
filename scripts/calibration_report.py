#!/usr/bin/env python3
"""Report calibration without modifying the specified database."""
import argparse
import json
import sqlite3
import sys
from contextlib import closing
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'backend'))
from app.calibration import calibration_report
from app.checkin import today_hkt


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--db', required=True, type=Path, help='private offline SQLite copy (opened read-only)')
    parser.add_argument('--days', type=int, default=365, choices=range(1, 366), metavar='1..365')
    args = parser.parse_args()
    path = args.db.resolve(strict=True)
    if 'PersonalHealthHub' in path.parts or path.name == 'health-hub.sqlite3':
        parser.error('Use a private offline copy, never a live hub database')
    uri = path.as_uri() + '?mode=ro&immutable=1'
    with closing(sqlite3.connect(uri, uri=True)) as connection:
        print(json.dumps(calibration_report(connection, today_hkt(), args.days), ensure_ascii=False, indent=2))


if __name__ == '__main__':
    main()

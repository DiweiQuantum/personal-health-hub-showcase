#!/usr/bin/env python3
"""P2 aggregate-only audit of an existing private sqlite3 .backup snapshot.

The source must be a standalone backup, not the live WAL database. No writes to
source; route tables and masked caches are disposable in-memory SQLite state.
"""
from __future__ import annotations

import argparse
import json
import sqlite3
import stat
import sys
from contextlib import closing
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'backend'))
from app.hubanalytics.routes import DEFAULT_MASK_M, rebuild_routes


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('snapshot', type=Path)
    args = parser.parse_args()
    path = args.snapshot.resolve(strict=True)
    root = Path.home() / 'Library/Application Support/PersonalHealthHub'
    if (path.parent.parent != root.resolve() or not path.parent.name.startswith('p2-private-audit.') or
            path.name != 'source.sqlite3' or stat.S_IMODE(path.parent.stat().st_mode) != 0o700 or
            stat.S_IMODE(path.stat().st_mode) != 0o600 or Path(str(path) + '-wal').exists()):
        parser.error('requires a private, standalone P2 backup; never use the live database')
    with (closing(sqlite3.connect(path.as_uri() + '?mode=ro&immutable=1', uri=True)) as source,
          closing(sqlite3.connect(':memory:')) as derived):
        source.execute('PRAGMA query_only=ON')
        derived.execute('PRAGMA foreign_keys=ON')
        report = rebuild_routes(source, output=derived, mask_m=DEFAULT_MASK_M)
    print(json.dumps(report, ensure_ascii=False))


if __name__ == '__main__':
    main()

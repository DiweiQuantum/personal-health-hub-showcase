#!/usr/bin/env python3
"""Create and verify a consistent SQLite Backup API snapshot.

This tool never reads table values. The manifest contains only schema metadata,
object names/counts and aggregate row counts.
"""
from __future__ import annotations

import argparse
import json
import os
import sqlite3
from pathlib import Path


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("source", type=Path)
    parser.add_argument("destination", type=Path)
    args = parser.parse_args()
    args.destination.mkdir(mode=0o700, parents=True, exist_ok=False)
    source = sqlite3.connect(f"file:{args.source}?mode=ro", uri=True)
    target_path = args.destination / "health-hub.sqlite3"
    try:
        target = sqlite3.connect(target_path)
        try:
            source.backup(target)
            target.commit()
            integrity = target.execute("PRAGMA integrity_check").fetchone()[0]
            foreign_keys = target.execute("PRAGMA foreign_key_check").fetchall()
            versions = [row[0] for row in target.execute(
                "SELECT version FROM schema_migrations ORDER BY version"
            )]
            objects = [row[0] for row in target.execute(
                "SELECT name FROM sqlite_master WHERE type IN ('table','index','view') "
                "AND name NOT LIKE 'sqlite_%' ORDER BY type,name"
            )]
            counts = {}
            for table in ("activities", "activity_streams", "provider_records", "wellness_daily", "fitness_daily"):
                if target.execute(
                    "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table,)
                ).fetchone():
                    counts[table] = target.execute(f'SELECT COUNT(*) FROM "{table}"').fetchone()[0]
        finally:
            target.close()
    finally:
        source.close()
    os.chmod(target_path, 0o600)
    manifest = {
        "source": str(args.source),
        "snapshot": str(target_path),
        "integrity_check": integrity,
        "foreign_key_check_count": len(foreign_keys),
        "migration_versions": versions,
        "object_names": objects,
        "aggregate_counts": counts,
    }
    manifest_path = args.destination / "manifest.json"
    manifest_path.write_text(json.dumps(manifest, indent=2, sort_keys=True) + "\n")
    os.chmod(manifest_path, 0o600)
    print(json.dumps({k: manifest[k] for k in ("integrity_check", "foreign_key_check_count", "migration_versions")}, sort_keys=True))
    return 0 if integrity == "ok" and not foreign_keys else 1


if __name__ == "__main__":
    raise SystemExit(main())

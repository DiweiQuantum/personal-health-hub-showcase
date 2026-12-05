"""Add the GPS streams to Garmin rides that were imported without them, from the hub's own copy of the FIT files,
then rebuild the routes. Without --apply it only counts. --revert removes exactly what this added.

Changes data: run on the production database only after the user agreed. Nothing is sent anywhere; no position is
printed.
"""
from __future__ import annotations

import argparse
import json
import sqlite3
import sys
from pathlib import Path

from app.garmin_ingest import POSITION, decode_fit_file, sha256_file, store_positions
from app.hubanalytics.routes import configured_mask_m, rebuild_routes

DDL = ("CREATE TABLE IF NOT EXISTS position_backfill_log(stream_id INTEGER PRIMARY KEY, activity_id INTEGER NOT NULL,"
       " added_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP)")


def missing(connection: sqlite3.Connection) -> dict[str, int]:
    """{FIT sha256: activity id} of Garmin activities with a time stream and no position stream."""
    return {r[0]: r[1] for r in connection.execute(
        "SELECT a.source_revision, a.id FROM activities a WHERE a.source_system='garmin_fit' AND EXISTS("
        "SELECT 1 FROM activity_streams t WHERE t.activity_id=a.id AND t.stream_name='timestamp' AND t.time_basis='sample_index')"
        " AND NOT EXISTS(SELECT 1 FROM activity_streams s WHERE s.activity_id=a.id AND s.stream_name IN ('position_lat','latitude','latlng'))")}


def run(db: Path, raw_root: Path, apply: bool = False, decoder=decode_fit_file) -> dict[str, int]:
    connection = sqlite3.connect(db, timeout=30)
    try:
        wanted = missing(connection)
        result = {"without_positions": len(wanted), "files": 0, "with_positions": 0, "unaligned": 0, "added": 0,
                  "applied": int(apply)}
        for path in sorted(raw_root.rglob("*.fit")) if wanted else []:
            digest = sha256_file(path)
            if digest not in wanted:
                continue
            activity_id = wanted.pop(digest)
            result["files"] += 1
            decoded = decoder(path)
            positions = decoded.get("positions")
            if not positions:
                continue
            stored = connection.execute("SELECT values_json FROM activity_streams WHERE activity_id=? AND stream_name='timestamp'",
                                        (activity_id,)).fetchone()
            if len(json.loads(stored[0])) != len(positions[POSITION[0]]):
                result["unaligned"] += 1                       # never attach positions to a different time axis
                continue
            result["with_positions"] += 1
            if apply:
                with connection:
                    connection.execute(DDL)
                    for stream_id in store_positions(connection, activity_id, positions):
                        connection.execute("INSERT INTO position_backfill_log(stream_id, activity_id) VALUES (?,?)",
                                           (stream_id, activity_id))
                        result["added"] += 1
        if apply and result["added"]:
            result["routes"] = rebuild_routes(connection, mask_m=configured_mask_m())["route_count"]
        return result
    finally:
        connection.close()


def revert(db: Path) -> dict[str, int]:
    connection = sqlite3.connect(db, timeout=30)
    try:
        with connection:
            connection.execute(DDL)
            removed = connection.execute("DELETE FROM activity_streams WHERE id IN (SELECT stream_id FROM position_backfill_log)").rowcount
            connection.execute("DELETE FROM position_backfill_log")
        routes = rebuild_routes(connection, mask_m=configured_mask_m())["route_count"]
        return {"removed": removed, "routes": routes}
    finally:
        connection.close()


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--db", required=True, type=Path)
    parser.add_argument("--raw", type=Path, help="the hub's raw/garmin-fit directory")
    parser.add_argument("--apply", action="store_true")
    parser.add_argument("--revert", action="store_true")
    args = parser.parse_args()
    if not args.db.is_file() or (not args.revert and (args.raw is None or not args.raw.is_dir())):
        parser.error("database or raw directory not found")
    print(json.dumps(revert(args.db) if args.revert else run(args.db, args.raw, args.apply), sort_keys=True))
    return 0


if __name__ == "__main__":
    sys.exit(main())

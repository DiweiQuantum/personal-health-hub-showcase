"""One-off correction (2026-11-23): Strava TCX/GPX activities take their sport from activities.csv.

Samsung Health wrote Sport="Running" into every TCX it exported, so the Strava history import
recorded rides and pool swims as running. Strava's own catalog (activities.csv, "活动类型")
is what the user set, and it matches the evidence (speed, HR, bike gear). FIT files carry a
reliable sport field and are left alone.

Only activities whose catalog sport class differs from the stored one are changed. Each gets
activity_type set to the FIT-style name and a quality flag "type_from_catalog:<old>", so the
change is visible and reversible. The canonical activity_type copied from this same activity
(canonical_activity_fields, source_activity_id = it) is updated in the same transaction; a group
whose activity_type comes from another member is reported and left alone. Dry-run by default; prints one JSON summary (IDs and types only, no values).

  python -m app.strava_type_fix --db <hub db> --catalog <export>/activities.csv [--apply]
"""
from __future__ import annotations

import argparse
import csv
import json
import sqlite3
import sys
from pathlib import Path
from typing import Any

from .hubanalytics.l2 import sport_of

CATALOG_TYPES = {"骑行": "cycling", "模拟骑行": "virtualride", "虚拟骑行": "virtualride", "跑步": "running",
                 "游泳": "swimming", "健走": "walking", "步行": "walking", "远足": "hiking", "徒步": "hiking",
                 "划船": "rowing", "举重训练": "weighttraining", "Ride": "cycling", "Virtual Ride": "virtualride",
                 "Run": "running", "Swim": "swimming", "Walk": "walking", "Hike": "hiking", "Rowing": "rowing",
                 "Weight Training": "weighttraining"}
ID_COLUMNS = ("活动 ID", "Activity ID")
TYPE_COLUMNS = ("活动类型", "Activity Type")


def load_catalog(path: Path) -> dict[str, str]:
    with path.open(encoding="utf-8-sig", newline="") as handle:
        rows = list(csv.reader(handle))
    header = rows[0]
    id_i = next(header.index(c) for c in ID_COLUMNS if c in header)
    type_i = next(header.index(c) for c in TYPE_COLUMNS if c in header)
    return {r[id_i]: r[type_i] for r in rows[1:] if len(r) > max(id_i, type_i)}


def plan(connection: sqlite3.Connection, catalog: dict[str, str]) -> list[dict[str, Any]]:
    rows = connection.execute(
        "SELECT a.id, a.source_record_id, a.activity_type, a.quality_flags, fp.format,"
        " (SELECT COUNT(*) FROM canonical_activity_fields f JOIN canonical_activity_members m ON m.group_id=f.group_id"
        "   WHERE m.activity_id=a.id AND f.field_name='activity_type' AND f.source_activity_id<>a.id) AS overridden"
        " FROM activities a JOIN activity_file_fingerprints fp ON fp.activity_id=a.id"
        " WHERE a.source_system='strava_export' AND fp.format IN ('tcx','gpx')").fetchall()
    changes = []
    for aid, rid, current, flags, fmt, overridden in rows:
        wanted = CATALOG_TYPES.get(catalog.get(rid, ""))
        if not wanted or sport_of(wanted) == sport_of(current):
            continue
        changes.append({"activity_id": aid, "strava_id": rid, "format": fmt, "from": current, "to": wanted,
                        "catalog": catalog[rid], "flags": flags, "canonical_override": bool(overridden)})
    return changes


def apply(connection: sqlite3.Connection, changes: list[dict[str, Any]]) -> int:
    done = 0
    with connection:
        for c in changes:
            if c["canonical_override"]:
                continue
            flags = json.loads(c["flags"] or "[]")
            flags = sorted(set(flags) | {f"type_from_catalog:{c['from']}"})
            cur = connection.execute("UPDATE activities SET activity_type=?, quality_flags=? WHERE id=? AND activity_type=?",
                                     (c["to"], json.dumps(flags), c["activity_id"], c["from"]))
            done += cur.rowcount
            connection.execute("UPDATE canonical_activity_fields SET value_json=? WHERE source_activity_id=?"
                               " AND field_name='activity_type' AND value_json=?",
                               (json.dumps(c["to"]), c["activity_id"], json.dumps(c["from"])))
    return done


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--db", type=Path, required=True)
    parser.add_argument("--catalog", type=Path, required=True)
    parser.add_argument("--apply", action="store_true")
    args = parser.parse_args(argv)
    uri = f"file:{args.db}" + ("" if args.apply else "?mode=ro")
    connection = sqlite3.connect(uri, uri=True, timeout=30)
    try:
        changes = plan(connection, load_catalog(args.catalog))
        summary: dict[str, Any] = {"apply": args.apply, "candidates": len(changes), "by_change": {}}
        for c in changes:
            key = f"{c['from']}->{c['to']}"
            summary["by_change"][key] = summary["by_change"].get(key, 0) + 1
        summary["canonical_override_skipped"] = sum(c["canonical_override"] for c in changes)
        summary["activity_ids"] = [c["activity_id"] for c in changes]
        if args.apply:
            summary["updated"] = apply(connection, changes)
    finally:
        connection.close()
    print(json.dumps(summary, ensure_ascii=False, sort_keys=True))
    return 0


if __name__ == "__main__":
    sys.exit(main())

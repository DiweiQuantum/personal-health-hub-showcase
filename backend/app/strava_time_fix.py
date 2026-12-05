"""Versioned, re-runnable repair of Strava export start times (fix v1).

Cause: the "Activity Date" column of a Strava export is UTC, and the October import stored it unchanged in
start_time_local. A few rows also have a wrong or missing start_time_utc (a broken FIT session clock, or a
file without timestamps).

  utc    kept unless missing or more than 26 h from the export date; then the first stream timestamp (when
         it agrees with the export date) or the export date itself, both of which are UTC
  zone   offset recorded by another source for the same session; else Asia/Hong_Kong when the activity has
         no GPS or starts at 95..125 degrees east; else the whole-hour solar offset of the start longitude
         (approximate, flagged)
  local  = utc converted to that zone

Only activities and the Strava-sourced rows of canonical_activity_fields change; source_payloads and streams
are untouched. Old values are kept in strava_time_fix_log (revert() restores them). Fixed rows carry the
flag FIX_FLAG, which makes their local time trusted and keeps a second run from touching them.

  python -m app.strava_time_fix --db PATH            dry run (counts only)
  python -m app.strava_time_fix --db PATH --apply
  python -m app.strava_time_fix --db PATH --revert
"""
from __future__ import annotations

import argparse
import json
import sqlite3
from collections import Counter
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from .reconcile import DEFAULT_TZ, LOCAL_FIX_FLAG as FIX_FLAG, parse_local, parse_utc

VERSION = "strava-time-fix-v1"
MAX_GAP = timedelta(hours=26)
HOME_LONGITUDE = (95.0, 125.0)
DDL = ("CREATE TABLE IF NOT EXISTS strava_time_fix_log(activity_id INTEGER NOT NULL, version TEXT NOT NULL,"
       " old_utc TEXT, old_local TEXT, old_flags TEXT NOT NULL, old_fields_json TEXT NOT NULL, new_utc TEXT NOT NULL,"
       " new_local TEXT NOT NULL, utc_basis TEXT NOT NULL, zone_basis TEXT NOT NULL, applied_at TEXT NOT NULL,"
       " PRIMARY KEY(activity_id, version))")


def _first(connection, activity_id: int, names: tuple[str, ...], pick) -> Any:
    marks = ",".join("?" * len(names))
    for (raw,) in connection.execute(
            f"SELECT values_json FROM activity_streams WHERE activity_id=? AND stream_name IN ({marks}) ORDER BY id DESC",
            (activity_id, *names)):
        try:
            for value in json.loads(raw):
                got = pick(value)
                if got is not None:
                    return got
        except (ValueError, TypeError):
            continue
    return None


def _longitude(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or value == 0:
        return None
    if abs(value) > 180:                      # FIT semicircles
        value = value * 180 / 2 ** 31
    return float(value) if abs(value) <= 180 else None


def resolve_utc(stored: datetime | None, export: datetime | None, first_stream: datetime | None) -> tuple[datetime | None, str]:
    """export = the export date read as UTC."""
    if stored is not None and (export is None or abs(stored - export) <= MAX_GAP):
        return stored, "stored"
    if export is None:
        return None, "unresolved"
    if first_stream is not None and abs(first_stream - export) <= MAX_GAP:
        return first_stream, "first_stream_timestamp"
    return export, "export_date"


def peer_offset(connection, activity_id: int, utc: datetime) -> timedelta | None:
    rows = connection.execute(
        "SELECT b.start_time_utc, b.start_time_local FROM canonical_activity_members m"
        " JOIN canonical_activity_members n ON n.group_id=m.group_id JOIN activities b ON b.id=n.activity_id"
        " WHERE m.activity_id=? AND b.source_system IN ('garmin_fit','intervals_icu') ORDER BY b.source_system, b.id",
        (activity_id,)).fetchall()
    for peer_utc, peer_local in rows:
        a, b = parse_utc(peer_utc), parse_local(peer_local)
        if a is None or b is None or abs(a - utc) > timedelta(hours=1):
            continue
        minutes = round((b - a.replace(tzinfo=None)).total_seconds() / 900) * 15
        if -12 * 60 <= minutes <= 14 * 60:
            return timedelta(minutes=minutes)
    return None


def local_time(connection, activity_id: int, utc: datetime) -> tuple[str, str]:
    offset = peer_offset(connection, activity_id, utc)
    if offset is not None:
        zone, basis = timezone(offset), "peer_source"
    else:
        lon = _first(connection, activity_id, ("position_long", "longitude"), _longitude)
        if lon is None or HOME_LONGITUDE[0] <= lon <= HOME_LONGITUDE[1]:
            zone, basis = ZoneInfo(DEFAULT_TZ), "default_zone" if lon is None else "gps_home_range"
        else:
            zone, basis = timezone(timedelta(hours=round(lon / 15))), "gps_solar_approximate"
    return utc.astimezone(zone).replace(tzinfo=None, microsecond=0).isoformat(), basis


def plan(connection: sqlite3.Connection) -> list[dict[str, Any]]:
    out = []
    rows = connection.execute("SELECT id, start_time_utc, start_time_local, quality_flags FROM activities"
                              " WHERE source_system='strava_export' ORDER BY id").fetchall()
    for aid, old_utc, old_local, flags_json in (tuple(r) for r in rows):
        flags = json.loads(flags_json or "[]")
        if FIX_FLAG in flags:
            continue
        export = parse_local(old_local)
        export = None if export is None else export.replace(tzinfo=timezone.utc)
        stored = parse_utc(old_utc)
        first = None
        if stored is None or (export and abs(stored - export) > MAX_GAP):
            first = _first(connection, aid, ("timestamp",), parse_utc)
        utc, utc_basis = resolve_utc(stored, export, first)
        if utc is None:
            continue
        local, zone_basis = local_time(connection, aid, utc)
        out.append({"activity_id": aid, "old_utc": old_utc, "old_local": old_local, "old_flags": flags_json or "[]",
                    "new_utc": utc.isoformat(), "new_local": local, "utc_basis": utc_basis, "zone_basis": zone_basis})
    return out


def summary(changes: list[dict]) -> dict[str, Any]:
    day = Counter()
    for c in changes:
        old = (c["old_local"] or "")[:10]
        day["local_date_changed"] += bool(old) and old != c["new_local"][:10]
    return {"version": VERSION, "rows": len(changes), "utc_basis": dict(Counter(c["utc_basis"] for c in changes)),
            "zone_basis": dict(Counter(c["zone_basis"] for c in changes)),
            "raw_local_date_changed": day["local_date_changed"]}


def apply(connection: sqlite3.Connection) -> dict[str, Any]:
    now = datetime.now(timezone.utc).isoformat()
    with connection:
        connection.execute(DDL)
        changes = plan(connection)
        for c in changes:
            aid = c["activity_id"]
            fields = [tuple(r) for r in connection.execute(
                "SELECT group_id, field_name, value_json FROM canonical_activity_fields WHERE source_activity_id=?"
                " AND field_name IN ('start_time_utc','start_time_local')", (aid,))]
            connection.execute(
                "INSERT OR REPLACE INTO strava_time_fix_log VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                (aid, VERSION, c["old_utc"], c["old_local"], c["old_flags"], json.dumps(fields), c["new_utc"],
                 c["new_local"], c["utc_basis"], c["zone_basis"], now))
            flags = set(json.loads(c["old_flags"])) | {FIX_FLAG}
            if c["utc_basis"] != "stored":
                flags.add("utc_repaired")
            if c["zone_basis"] == "gps_solar_approximate":
                flags.add("zone_approximate")
            connection.execute("UPDATE activities SET start_time_utc=?, start_time_local=?, quality_flags=? WHERE id=?",
                               (c["new_utc"], c["new_local"], json.dumps(sorted(flags)), aid))
            for name, value in (("start_time_utc", c["new_utc"]), ("start_time_local", c["new_local"])):
                connection.execute("UPDATE canonical_activity_fields SET value_json=? WHERE source_activity_id=?"
                                   " AND field_name=?", (json.dumps(value), aid, name))
    return summary(changes)


def revert(connection: sqlite3.Connection) -> int:
    with connection:
        connection.execute(DDL)
        rows = [tuple(r) for r in connection.execute(
            "SELECT activity_id, old_utc, old_local, old_flags, old_fields_json FROM strava_time_fix_log WHERE version=?",
            (VERSION,))]
        for aid, utc, local, flags, fields in rows:
            connection.execute("UPDATE activities SET start_time_utc=?, start_time_local=?, quality_flags=? WHERE id=?",
                               (utc, local, flags, aid))
            for group_id, name, value in json.loads(fields):
                connection.execute("UPDATE canonical_activity_fields SET value_json=? WHERE group_id=? AND field_name=?"
                                   " AND source_activity_id=?", (value, group_id, name, aid))
        connection.execute("DELETE FROM strava_time_fix_log WHERE version=?", (VERSION,))
    return len(rows)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--db", type=Path, required=True)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--apply", action="store_true")
    mode.add_argument("--revert", action="store_true")
    args = parser.parse_args(argv)
    if not args.db.is_file():
        parser.error("database not found")
    writing = args.apply or args.revert
    connection = sqlite3.connect(args.db if writing else f"file:{args.db}?mode=ro", uri=not writing, timeout=30)
    try:
        result = apply(connection) if args.apply else {"reverted": revert(connection)} if args.revert \
            else {"dry_run": True, **summary(plan(connection))}
    finally:
        connection.close()
    print(json.dumps(result, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

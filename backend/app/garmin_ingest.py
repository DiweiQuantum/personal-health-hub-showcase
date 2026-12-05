"""Import Garmin FIT files synced by GarminTraining into the hub database.

Run hourly (launchd). Idempotent and safe to re-run:

* Identity is the FIT content SHA-256. A file whose hash is already stored as a
  garmin_fit source_revision (or in activity_file_fingerprints.raw_sha256) is
  skipped, whatever its file name; GarminTraining renames files, so names are
  not stable.
* source_record_id is the Garmin activity ID from GarminTraining's
  master_index.json; files missing from the index fall back to the file stem.
* activity_type comes from the GarminTraining index (Garmin's own type key), or
  the FIT session sport, never a hard-coded default.
* Only timestamp/power/heart_rate/cadence streams are stored. GPS is never read
  into the database.
* Does NOT call Database.initialize(): that takes a full backup on every open.
  The hub service owns schema migrations; this job refuses to run on a schema
  version it was not written for.

Output is one JSON line of counts (no activity values).
"""
from __future__ import annotations

import argparse
import hashlib
import json
import sqlite3
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import TYPE_CHECKING, Any, Callable

if TYPE_CHECKING:
    from .raw_archive import RawArchive

SUPPORTED_SCHEMA = 4
STREAMS = ("timestamp", "power", "heart_rate", "cadence")
POSITION = ("position_lat", "position_long")          # FIT semicircles, one slot per record so that it stays on the time axis


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for block in iter(lambda: handle.read(1 << 20), b""):
            digest.update(block)
    return digest.hexdigest()


def _first(record: dict[str, Any], *names: str) -> Any:
    for name in names:
        if record.get(name) is not None:
            return record[name]
    return None


def _iso_utc(value: Any) -> str | None:
    if value is None:
        return None
    if hasattr(value, "astimezone"):
        return value.astimezone(timezone.utc).isoformat()
    return str(value)


def decode_fit_file(path: Path) -> dict[str, Any]:
    """Decode a FIT file into an activity summary, its sensor streams and, for outdoor activities, its positions
    (kept in the hub only; the route pages show them with both ends masked)."""
    from garmin_fit_sdk import Decoder, Stream

    messages, errors = Decoder(Stream.from_file(str(path))).read()
    sessions = messages.get("session_mesgs", [])
    session = sessions[0] if sessions else {}
    records = messages.get("record_mesgs", [])
    streams = {name: [] for name in STREAMS}
    for record in records:
        for name in STREAMS:
            value = record.get(name)
            if value is not None:
                streams[name].append(_iso_utc(value) if name == "timestamp" else value)
    start = _first(session, "start_time") or (records[0].get("timestamp") if records else None)
    sport = _first(session, "sub_sport", "sport")
    positions = None
    timed = [r for r in records if r.get("timestamp") is not None]
    if len(timed) == len(records) and any(r.get(POSITION[0]) is not None and r.get(POSITION[1]) is not None for r in records):
        positions = {name: [r.get(name) for r in records] for name in POSITION}
    return {
        "positions": positions,
        "sport": str(sport).lower() if sport is not None else None,
        "start_time_utc": _iso_utc(start),
        "duration_s": _first(session, "total_timer_time", "total_elapsed_time"),
        "distance_m": _first(session, "total_distance"),
        "elevation_gain_m": _first(session, "total_ascent"),
        "average_power_w": _first(session, "avg_power"),
        "normalized_power_w": _first(session, "normalized_power"),
        "average_hr_bpm": _first(session, "avg_heart_rate"),
        "max_hr_bpm": _first(session, "max_heart_rate"),
        "average_cadence_rpm": _first(session, "avg_cadence"),
        "streams": streams,
        "decoder_errors": len(errors),
    }


def store_positions(connection: sqlite3.Connection, activity_id: int, positions: dict) -> list[int]:
    """Insert the two position streams; returns the new row ids."""
    added = []
    for name in POSITION:
        cursor = connection.execute(
            "INSERT OR IGNORE INTO activity_streams(activity_id, stream_name, unit, time_basis, values_json) VALUES (?,?,?,?,?)",
            (activity_id, name, "semicircles", "sample_index", json.dumps(positions[name], separators=(",", ":"))))
        if cursor.rowcount:
            added.append(cursor.lastrowid)
    return added


def load_index(garmin_root: Path) -> dict[str, dict[str, Any]]:
    """Map FIT path (relative to the GarminTraining root) -> index entry."""
    path = garmin_root / "indexes" / "master_index.json"
    if not path.exists():
        return {}
    data = json.loads(path.read_text(encoding="utf-8"))
    return {entry["files"]["fit"]: entry for entry in data.get("activities", [])
            if isinstance(entry, dict) and entry.get("files", {}).get("fit")}


def known_hashes(connection: sqlite3.Connection) -> set[str]:
    hashes = {row[0] for row in connection.execute(
        "SELECT source_revision FROM activities WHERE source_system='garmin_fit'")}
    hashes |= {row[0] for row in connection.execute(
        "SELECT raw_sha256 FROM activity_file_fingerprints WHERE raw_sha256 IS NOT NULL")}
    return hashes


def check_schema(connection: sqlite3.Connection) -> None:
    version = connection.execute("SELECT COALESCE(MAX(version),0) FROM schema_migrations").fetchone()[0]
    if version != SUPPORTED_SCHEMA:
        raise RuntimeError(f"unsupported_schema_version:{version}")


def ingest(db_path: Path, garmin_root: Path, *, dry_run: bool = False,
           decoder: Callable[[Path], dict[str, Any]] = decode_fit_file,
           raw_archive: "RawArchive | None" = None) -> dict[str, int]:
    if not db_path.exists():
        raise RuntimeError("hub_database_missing")
    connection = sqlite3.connect(db_path, timeout=30)
    try:
        connection.execute("PRAGMA foreign_keys=ON")
        connection.execute("PRAGMA busy_timeout=30000")
        check_schema(connection)
        index = load_index(garmin_root)
        seen = known_hashes(connection)
        result = {"files_seen": 0, "imported": 0, "already_present": 0,
                  "decode_failed": 0, "not_in_index": 0, "dry_run": int(dry_run)}
        if raw_archive is not None:
            result["raw_archived"] = 0
        for path in sorted((garmin_root / "raw").rglob("*.fit")):
            result["files_seen"] += 1
            digest = sha256_file(path)
            if raw_archive is not None and not dry_run:
                entry_for_archive = index.get(str(path.relative_to(garmin_root))) or {}
                summary = entry_for_archive.get("summary") or {}
                km = summary.get("distance_km") if isinstance(summary, dict) else None
                _, created = raw_archive.store_garmin_fit(
                    path.read_bytes(), start_local=entry_for_archive.get("start_time_local"),
                    type_key=entry_for_archive.get("activity_type"),
                    distance_m=float(km) * 1000 if isinstance(km, (int, float)) else None,
                    activity_id=str(entry_for_archive.get("activity_id") or f"sha{digest[:16]}"))  # never the file stem: it can carry place names
                result["raw_archived"] += int(created)
            if digest in seen:
                result["already_present"] += 1
                continue
            entry = index.get(str(path.relative_to(garmin_root)))
            if entry is None:
                result["not_in_index"] += 1
            try:
                decoded = decoder(path)
            except Exception:
                result["decode_failed"] += 1
                continue
            if not decoded.get("start_time_utc"):
                result["decode_failed"] += 1
                continue
            activity_type = (entry or {}).get("activity_type") or decoded.get("sport") or "unknown"
            flags = ["decoder_errors"] if decoded.get("decoder_errors") else []
            if dry_run:
                result["imported"] += 1
                seen.add(digest)
                continue
            with connection:  # one transaction per activity
                cursor = connection.execute(
                    """INSERT INTO activities(source_system, source_record_id, source_revision, activity_type,
                           start_time_utc, start_time_local, duration_s, distance_m, elevation_gain_m,
                           average_power_w, normalized_power_w, average_hr_bpm, max_hr_bpm,
                           average_cadence_rpm, quality_flags, acquisition_source, source_device)
                       VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                    ("garmin_fit", str((entry or {}).get("activity_id") or path.stem), digest, activity_type,
                     decoded["start_time_utc"], (entry or {}).get("start_time_local"),
                     decoded.get("duration_s"), decoded.get("distance_m"), decoded.get("elevation_gain_m"),
                     decoded.get("average_power_w"), decoded.get("normalized_power_w"),
                     decoded.get("average_hr_bpm"), decoded.get("max_hr_bpm"),
                     decoded.get("average_cadence_rpm"), json.dumps(flags, separators=(",", ":")),
                     "garmin_connect_sync", "garmin"),
                )
                activity_id = cursor.lastrowid
                for name in STREAMS:
                    values = decoded.get("streams", {}).get(name) or []
                    if values:
                        connection.execute(
                            "INSERT OR IGNORE INTO activity_streams(activity_id, stream_name, unit, time_basis, values_json)"
                            " VALUES (?,?,?,?,?)",
                            (activity_id, name, "provider", "sample_index",
                             json.dumps(values, default=str, separators=(",", ":"))),
                        )
                if decoded.get("positions"):
                    store_positions(connection, activity_id, decoded["positions"])
            seen.add(digest)
            result["imported"] += 1
        if not dry_run:
            from .reconcile import reconcile_new
            reconciled = reconcile_new(connection)
            result.update({f"reconcile_{k}": v for k, v in reconciled.items()})
            from .hubanalytics.jobs import compute
            analytics = compute(connection)["summary"]
            result["analytics_sessions"] = analytics.get("sessions", 0)
            if result["imported"]:
                from .hubanalytics.routes import configured_mask_m, rebuild_routes
                try:                                    # otherwise a new ride has no route until someone rebuilds by hand
                    connection.commit()
                    result["routes"] = rebuild_routes(connection, mask_m=configured_mask_m())["route_count"]
                except Exception as error:              # the import stands; the next one tries again
                    result["routes_error"] = type(error).__name__
            if analytics.get("l2_error"):
                result["analytics_error"] = "l2:" + analytics["l2_error"]
        return result
    finally:
        connection.close()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--db", type=Path, required=True)
    parser.add_argument("--garmin-root", type=Path, required=True)
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--status-file", type=Path, help="write a value-free run status JSON here")
    parser.add_argument("--raw-archive", type=Path, help="L0 raw archive root; FIT files are copied there")
    args = parser.parse_args(argv)
    started = datetime.now(timezone.utc).isoformat()
    try:
        from .raw_archive import RawArchive
        result = ingest(args.db, args.garmin_root, dry_run=args.dry_run,
                        raw_archive=RawArchive(args.raw_archive) if args.raw_archive else None)
    except Exception as exc:  # never print activity values
        error = {"error": type(exc).__name__, "detail": str(exc)[:80]}
        print(json.dumps(error), flush=True)
        if args.status_file:
            from .hub_status import write_status_file
            write_status_file(args.status_file, {"last_run_at": started, "ok": False, **error})
        return 1
    print(json.dumps(result, sort_keys=True), flush=True)
    ok = not result["decode_failed"]
    if args.status_file:
        from .hub_status import write_status_file
        write_status_file(args.status_file, {"last_run_at": started, "ok": ok, **result})
    return 0 if ok else 2


if __name__ == "__main__":
    sys.exit(main())

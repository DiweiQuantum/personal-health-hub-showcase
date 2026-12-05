from __future__ import annotations

import argparse
import json
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from garmin_fit_sdk import Decoder, Stream

from .db import Database
from .sync import fit_fingerprint, import_activity, discover_fit_files


def _value(record: dict[str, Any], *names: str) -> Any:
    for name in names:
        if record.get(name) is not None:
            return record[name]
    return None


def decode_fit(path: Path) -> dict[str, Any]:
    messages, errors = Decoder(Stream.from_file(str(path))).read()
    sessions = messages.get("session_mesgs", [])
    session = sessions[0] if sessions else {}
    records = messages.get("record_mesgs", [])
    timestamps = [_value(r, "timestamp") for r in records if _value(r, "timestamp") is not None]
    powers = [_value(r, "power") for r in records if _value(r, "power") is not None]
    hrs = [_value(r, "heart_rate") for r in records if _value(r, "heart_rate") is not None]
    cadence = [_value(r, "cadence") for r in records if _value(r, "cadence") is not None]
    start = _value(session, "start_time") or (timestamps[0] if timestamps else None)
    if hasattr(start, "isoformat"):
        start = start.astimezone(timezone.utc).isoformat()
    else:
        start = str(start) if start else "unknown"
    activity_id = _value(session, "local_timestamp", "timestamp") or path.stem
    if hasattr(activity_id, "isoformat"):
        activity_id = activity_id.isoformat()
    activity = {
        "source_record_id": path.stem,
        "source_revision": fit_fingerprint(path),
        "activity_type": "cycling",
        "start_time_utc": start,
        "duration_s": _value(session, "total_timer_time", "total_elapsed_time"),
        "distance_m": _value(session, "total_distance"),
        "elevation_gain_m": _value(session, "total_ascent"),
        "average_power_w": _value(session, "avg_power"),
        "normalized_power_w": _value(session, "normalized_power"),
        "average_hr_bpm": _value(session, "avg_heart_rate"),
        "max_hr_bpm": _value(session, "max_heart_rate"),
        "average_cadence_rpm": _value(session, "avg_cadence"),
        "quality_flags": ["decoder_errors"] if errors else [],
    }
    return {"activity": activity, "streams": {"timestamp": timestamps, "power": powers, "heart_rate": hrs, "cadence": cadence}, "decoder_errors": len(errors), "record_count": len(records)}


def import_fit_tree(db: Database, root: Path) -> dict[str, int]:
    files = discover_fit_files(root)
    imported = 0
    existing = 0
    errors = 0
    for path in files:
        try:
            decoded = decode_fit(path)
            before = db.connection.execute("select count(*) from activities").fetchone()[0]
            activity_id = import_activity(db, decoded["activity"], list(decoded["streams"]), "garmin_fit")
            after = db.connection.execute("select count(*) from activities").fetchone()[0]
            if after > before:
                imported += 1
                for name, values in decoded["streams"].items():
                    db.connection.execute("insert or ignore into activity_streams(activity_id,stream_name,unit,time_basis,values_json) values(?,?,?,?,?)", (activity_id, name, "provider", "sample_index", json.dumps(values, default=str, separators=(",", ":"))))
                db.connection.commit()
            else:
                existing += 1
            errors += decoded["decoder_errors"]
        except Exception:
            errors += 1
    return {"files_seen": len(files), "imported": imported, "already_present": existing, "errors": errors}


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--fit-root", type=Path, required=True)
    parser.add_argument("--db", type=Path, required=True)
    args = parser.parse_args()
    db = Database(args.db)
    db.initialize()
    print(json.dumps(import_fit_tree(db, args.fit_root), sort_keys=True))
    db.close()
    return 0

if __name__ == "__main__":
    raise SystemExit(main())

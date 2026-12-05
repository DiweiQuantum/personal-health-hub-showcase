from __future__ import annotations

import hashlib
import json
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .db import Database


def import_activity(db: Database, activity: dict[str, Any], stream_names: list[str], source_system: str = "garmin_fit") -> int:
    revision = str(activity.get("source_revision", "1"))
    existing = db.connection.execute(
        "select id from activities where source_system=? and source_record_id=? and source_revision=?",
        (source_system, str(activity["source_record_id"]), revision),
    ).fetchone()
    if existing:
        return int(existing[0])
    flags = json.dumps(activity.get("quality_flags", []), separators=(",", ":"))
    cur = db.connection.execute(
        """insert into activities(source_system,source_record_id,source_revision,activity_type,start_time_utc,start_time_local,duration_s,distance_m,elevation_gain_m,average_power_w,normalized_power_w,average_hr_bpm,max_hr_bpm,average_cadence_rpm,quality_flags)
           values(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
        (source_system, str(activity["source_record_id"]), revision, activity.get("activity_type", "unknown"), activity["start_time_utc"], activity.get("start_time_local"), activity.get("duration_s"), activity.get("distance_m"), activity.get("elevation_gain_m"), activity.get("average_power_w"), activity.get("normalized_power_w"), activity.get("average_hr_bpm"), activity.get("max_hr_bpm"), activity.get("average_cadence_rpm"), flags),
    )
    db.connection.commit()
    return int(cur.lastrowid)


def fit_fingerprint(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for block in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def discover_fit_files(root: Path) -> list[Path]:
    return sorted(root.rglob("*.fit"))

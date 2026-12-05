"""Hub health and data-freshness status (value-free).

Reports whether the hub's background jobs are running on time and how recent each
data source is. Never returns health values, only timestamps, counts and states.

Status files (JSON) are written by the jobs into PERSONAL_HEALTH_HUB_STATUS_DIR:
  backup.json          {"last_run_at", "ok"}       written by deploy/hub/backup.py
  garmin-ingest.json   {"last_run_at", "ok", ...}  written by app.garmin_ingest --status-file
  archive.json         {"last_run_at", "ok", "dropbox_available", ...}  written by app.archive_job
GarminTraining's own sync writes indexes/sync_status.json under its data root.
"""
from __future__ import annotations

import json
import os
import sqlite3
import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

STATUS_VERSION = "hub-status-v1"

# A check is "stale" when its last successful run is older than this.
MAX_AGE = {
    "backup": timedelta(hours=26),          # daily at 03:30
    "garmin_ingest": timedelta(hours=2),    # hourly
    "garmin_sync": timedelta(hours=3),      # GarminTraining, hourly
    "archive": timedelta(hours=26),         # nightly at 04:00
    "coach_daily": timedelta(hours=26),     # optional, daily at 06:30
    "intervals_sync": timedelta(hours=3),   # optional, hourly
    "healthkit_upload": timedelta(hours=36),  # optional, phone uploads when the app is opened
    "nightscout_sync": timedelta(minutes=30),  # optional, every 5 min from the local Nightscout
}


def write_status_file(path: Path, payload: dict[str, Any]) -> None:
    """Atomically write a small status JSON file (mode 0600)."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(payload, handle, sort_keys=True)
        os.chmod(tmp, 0o600)
        os.replace(tmp, path)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise


def _parse_time(value: Any) -> datetime | None:
    if not isinstance(value, str) or not value:
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)


def _read_json(path: Path | None) -> dict[str, Any] | None:
    if path is None or not path.is_file():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def _job_check(name: str, data: dict[str, Any] | None, time_key: str, now: datetime,
               ok_key: str | None = "ok") -> dict[str, Any]:
    if data is None:
        return {"state": "unknown", "detail": "no_status_file"}
    last = _parse_time(data.get(time_key))
    if last is None:
        return {"state": "unknown", "detail": "no_timestamp"}
    age = now - last
    result: dict[str, Any] = {"last_run_at": last.astimezone(timezone.utc).isoformat(),
                              "age_minutes": round(age.total_seconds() / 60)}
    if ok_key is not None and data.get(ok_key) is not True:
        result["state"] = "failing"
    elif age > MAX_AGE[name]:
        result["state"] = "stale"
    else:
        result["state"] = "ok"
    return result


_RAW_CACHE: dict = {}


def _data_freshness(connection: sqlite3.Connection) -> dict[str, Any]:
    def one(sql: str) -> Any:
        try:
            return connection.execute(sql).fetchone()
        except sqlite3.Error:
            return None

    sources = {}
    try:
        rows = connection.execute(
            "SELECT source_system, COUNT(*), MAX(CASE WHEN start_time_utc != 'unknown' THEN start_time_utc END)"
            " FROM activities GROUP BY source_system ORDER BY source_system").fetchall()
    except sqlite3.Error:
        rows = []
    for source, count, latest in rows:
        sources[source] = {"activities": count, "latest_start_utc": latest}
    # The raw table is large (full scan ~1 s per aggregate). Samples only change when an upload batch
    # commits, so the aggregate is cached per (batch count, last commit) marker.
    marker = one("SELECT COUNT(*), MAX(committed_at) FROM healthkit_raw_batches")
    db_file = (one("PRAGMA database_list") or (None, None, ""))[2]
    key = (db_file, tuple(marker)) if marker is not None and db_file else None
    raw = _RAW_CACHE.get(key) if key else None
    if raw is None:
        raw = one("SELECT COUNT(*), MAX(ingested_at) FROM healthkit_raw_samples")
        if key and raw is not None:
            _RAW_CACHE.clear()
            _RAW_CACHE[key] = raw
    wellness = one("SELECT MAX(date_local) FROM wellness_daily")
    return {
        "activities_by_source": sources,
        "healthkit_raw": {"samples": raw[0] if raw else None, "latest_ingested_at": raw[1] if raw else None},
        "wellness_latest_date": wellness[0] if wellness else None,
    }


def build_status(connection: sqlite3.Connection, *, status_dir: Path | None,
                 garmin_root: Path | None, now: datetime | None = None) -> dict[str, Any]:
    now = now or datetime.now(timezone.utc)
    checks = {
        "backup": _job_check("backup", _read_json(status_dir / "backup.json" if status_dir else None),
                             "last_run_at", now),
        "garmin_ingest": _job_check("garmin_ingest",
                                    _read_json(status_dir / "garmin-ingest.json" if status_dir else None),
                                    "last_run_at", now),
        "garmin_sync": _job_check("garmin_sync",
                                  _read_json(garmin_root / "indexes" / "sync_status.json" if garmin_root else None),
                                  "last_sync", now, ok_key=None),
    }
    ingest = _read_json(status_dir / "garmin-ingest.json" if status_dir else None)
    if ingest and ingest.get("analytics_error") and checks["garmin_ingest"]["state"] == "ok":
        checks["garmin_ingest"].update(state="failing", detail="analytics_error")
    archive = _read_json(status_dir / "archive.json" if status_dir else None)
    checks["archive"] = _job_check("archive", archive, "last_run_at", now)
    if archive and archive.get("dropbox_available") is False and checks["archive"]["state"] == "ok":
        checks["archive"].update(state="stale", detail="dropbox_unavailable")
    sync = _read_json(garmin_root / "indexes" / "sync_status.json" if garmin_root else None)
    if sync and sync.get("failures") and checks["garmin_sync"]["state"] == "ok":
        checks["garmin_sync"]["state"] = "failing"
    # optional checks are reported but never change "overall" (the coach needs the user's API key)
    coach = _read_json(status_dir / "coach-daily.json" if status_dir else None)
    coach_check = _job_check("coach_daily", coach, "last_run_at", now)
    if coach and str(coach.get("skipped", "")).startswith("not_configured") and coach_check["state"] == "ok":
        coach_check.update(state="not_configured")
    intervals = _read_json(status_dir / "intervals-ingest.json" if status_dir else None)
    intervals_check = _job_check("intervals_sync", intervals, "last_run_at", now)
    if intervals and str(intervals.get("skipped", "")).startswith("not_configured") and intervals_check["state"] == "ok":
        intervals_check.update(state="not_configured", detail=str(intervals["skipped"]).split(":", 1)[1][:60])
    try:
        last_upload = connection.execute("SELECT MAX(committed_at) FROM healthkit_raw_batches").fetchone()[0]
    except sqlite3.Error:
        last_upload = None
    upload_check = _job_check("healthkit_upload", {"last_run_at": last_upload.replace(" ", "T") + "+00:00"}
                              if last_upload else None, "last_run_at", now, ok_key=None)
    if last_upload is None:
        upload_check = {"state": "unknown", "detail": "no_upload_yet"}
    ns = _read_json(status_dir / "nightscout-ingest.json" if status_dir else None)
    ns_check = _job_check("nightscout_sync", ns, "last_run_at", now)
    if ns and str(ns.get("skipped", "")).startswith("not_configured") and ns_check["state"] == "ok":
        ns_check.update(state="not_configured")
    optional_checks = {"coach_daily": coach_check, "intervals_sync": intervals_check, "healthkit_upload": upload_check,
                       "nightscout_sync": ns_check}
    states = {check["state"] for check in checks.values()}
    overall = "ok" if states == {"ok"} else ("failing" if "failing" in states else "degraded")
    return {
        "status_version": STATUS_VERSION,
        "generated_at": now.astimezone(timezone.utc).isoformat(),
        "overall": overall,
        "checks": checks,
        "optional_checks": optional_checks,
        "data": _data_freshness(connection),
    }

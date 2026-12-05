"""Sync intervals.icu (wellness, fitness, activities, athlete thresholds) into the hub.

Run hourly (launchd). intervals.icu is a reference source: its activities come from the same
Garmin / Apple Watch recordings the hub already has, so they go through reconciliation; its own
computed numbers (training load, eFTP, FTP, CTL/ATL) are kept as reference to check the hub's
algorithms against, and never overwrite hub values.

* Key: hub/secrets/intervals-icu.json {"api_key", "athlete_id"} (0600, owner only); falls back to
  the macOS keychain item used by the 2026-10-23 import. The key is never printed or logged.
* Window: re-fetches the last 14 days each run (intervals edits recent days); the first run starts
  7 days before the newest day of the earlier import.
* L0: every API response is stored byte-for-byte in the raw archive (intervals-icu/<sha>.json.gz).
* L1: wellness_daily / fitness_daily rows are upserted (same names and conventions as the earlier
  import); activities are append-only with source_revision = sha256 of the activity JSON.
* Athlete thresholds go to athlete_settings_history as intervals_* settings (reference only; the
  hub's TSS uses ftp_w, which only the user sets).
Output is one JSON line of counts (no values).
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import sqlite3
import stat
import sys
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable

PROVIDER = "intervals_icu"
WINDOW_DAYS = 14
FITNESS_FIELDS = {"ctl", "atl", "ctlLoad", "atlLoad"}
SKIP_FIELDS = {"id", "updated", "sportInfo", "locked", "tempWeight", "tempRestingHR", "comments"}
WELLNESS_UNITS = {"restingHR": "bpm", "hrvSDNN": "ms", "sleepSecs": "s", "steps": "count", "weight": "kg"}
SETTINGS = {"ftp": ("intervals_ftp_w", "W"), "indoor_ftp": ("intervals_indoor_ftp_w", "W"),
            "lthr": ("intervals_lthr_bpm", "bpm"), "max_hr": ("intervals_max_hr_bpm", "bpm"),
            "w_prime": ("intervals_w_prime_j", "J")}

REFERENCE_DDL = """
CREATE TABLE IF NOT EXISTS intervals_activity_reference(
  source_record_id TEXT NOT NULL, source_revision TEXT NOT NULL, date_local TEXT, activity_type TEXT,
  training_load REAL, intensity REAL, ftp REAL, eftp REAL, trimp REAL, np_w REAL, fetched_at TEXT NOT NULL,
  PRIMARY KEY(source_record_id, source_revision))
"""


class NotConfigured(Exception):
    pass


def load_key(path: Path, keychain: Callable[[], str] | None = None) -> tuple[str, str]:
    """(api_key, athlete_id). The file must be a regular 0600 file owned by this user."""
    try:
        fd = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
    except FileNotFoundError:
        if keychain is None:
            raise NotConfigured("key_missing") from None
        try:
            return keychain(), "0"
        except Exception:
            raise NotConfigured("key_missing_and_keychain_locked") from None
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or stat.S_IMODE(info.st_mode) != 0o600:
            raise NotConfigured("key_file_unsafe_permissions")
        raw = os.read(fd, 65536)
    finally:
        os.close(fd)
    try:
        data = json.loads(raw)
    except ValueError:
        raise NotConfigured("key_file_invalid_json") from None
    if not isinstance(data, dict) or not str(data.get("api_key", "")).strip():
        raise NotConfigured("key_file_incomplete")
    return str(data["api_key"]).strip(), str(data.get("athlete_id") or "0")


def _canonical(obj: Any) -> bytes:
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode()


def _num(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return float(value)


def window(connection: sqlite3.Connection, today: date) -> tuple[date, date]:
    row = connection.execute("SELECT state_json FROM provider_sync_state WHERE provider=? AND category='api_window'",
                             (PROVIDER,)).fetchone()
    if row:
        return today - timedelta(days=WINDOW_DAYS), today
    old = connection.execute("SELECT state_json FROM provider_sync_state WHERE provider=? AND category LIKE '%complete_range%'",
                             (PROVIDER,)).fetchone()
    try:
        newest = date.fromisoformat(json.loads(old[0])["newest"]) if old else today - timedelta(days=WINDOW_DAYS)
    except (KeyError, ValueError, TypeError):
        newest = today - timedelta(days=WINDOW_DAYS)
    return min(newest - timedelta(days=7), today - timedelta(days=WINDOW_DAYS)), today


def ingest_wellness(connection: sqlite3.Connection, rows: list[dict]) -> dict[str, int]:
    counts = {"wellness_values": 0, "fitness_values": 0}
    for row in rows:
        day = str(row.get("id") or "")[:10]
        try:
            date.fromisoformat(day)
        except ValueError:
            continue
        for name, value in row.items():
            v = _num(value)
            if v is None or name in SKIP_FIELDS:
                continue
            if name in FITNESS_FIELDS:
                connection.execute(
                    "INSERT INTO fitness_daily(date_local, metric_name, value, unit, source_system, definition_version)"
                    " VALUES (?,?,?,?,?, 'provider') ON CONFLICT(date_local, metric_name, source_system, definition_version)"
                    " DO UPDATE SET value=excluded.value", (day, name, v, None, PROVIDER))
                counts["fitness_values"] += 1
            else:
                connection.execute(
                    "INSERT INTO wellness_daily(date_local, metric_name, value, unit, source_system, source_device, aggregation)"
                    " VALUES (?,?,?,?,?, 'unconfirmed', 'provider_daily')"
                    " ON CONFLICT(date_local, metric_name, source_system, source_device, aggregation)"
                    " DO UPDATE SET value=excluded.value", (day, name, v, WELLNESS_UNITS.get(name), PROVIDER))
                counts["wellness_values"] += 1
    return counts


def ingest_activities(connection: sqlite3.Connection, rows: list[dict], fetched_at: str) -> dict[str, int]:
    counts = {"activities_seen": 0, "activities_new": 0}
    for act in rows:
        rid = str(act.get("id") or "")
        if not rid or not act.get("start_date_local"):
            continue
        counts["activities_seen"] += 1
        revision = hashlib.sha256(_canonical(act)).hexdigest()
        duration = _num(act.get("moving_time")) or _num(act.get("elapsed_time"))
        cur = connection.execute(
            "INSERT OR IGNORE INTO activities(source_system, source_record_id, source_revision, activity_type, start_time_utc,"
            " start_time_local, duration_s, distance_m, elevation_gain_m, average_power_w, normalized_power_w,"
            " average_hr_bpm, max_hr_bpm, average_cadence_rpm, acquisition_source, source_device)"
            " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (PROVIDER, rid, revision, str(act.get("type") or "unknown"), act.get("start_date") or "unknown",
             act.get("start_date_local"), duration, _num(act.get("distance")), _num(act.get("total_elevation_gain")),
             _num(act.get("icu_average_watts")) or _num(act.get("average_watts")), _num(act.get("icu_weighted_avg_watts")),
             _num(act.get("average_heartrate")), _num(act.get("max_heartrate")), _num(act.get("average_cadence")),
             "intervals_api", str(act.get("device_name") or "unknown")[:80]))
        counts["activities_new"] += cur.rowcount
        connection.execute(
            "INSERT OR IGNORE INTO intervals_activity_reference VALUES (?,?,?,?,?,?,?,?,?,?,?)",
            (rid, revision, str(act.get("start_date_local"))[:10], act.get("type"), _num(act.get("icu_training_load")),
             _num(act.get("icu_intensity")), _num(act.get("icu_ftp")), _num(act.get("icu_eftp")) or _num(act.get("icu_pm_ftp")),
             _num(act.get("trimp")), _num(act.get("icu_weighted_avg_watts")), fetched_at))
    return counts


def ingest_athlete(connection: sqlite3.Connection, athlete: dict, today: date) -> int:
    """Record cycling thresholds when they differ from the latest recorded value."""
    ride = next((s for s in athlete.get("sportSettings") or []
                 if any(t in ("Ride", "VirtualRide") for t in (s.get("types") or []))), None)
    if not ride:
        return 0
    written = 0
    for field, (name, unit) in SETTINGS.items():
        value = _num(ride.get(field))
        if value is None or value <= 0:
            continue
        last = connection.execute("SELECT value_json FROM athlete_settings_history WHERE setting_name=? AND source_system=?"
                                  " ORDER BY effective_from DESC LIMIT 1", (name, PROVIDER)).fetchone()
        if last and float(json.loads(last[0])) == value:
            continue
        connection.execute("INSERT OR REPLACE INTO athlete_settings_history(setting_name, value_json, unit, effective_from,"
                           " source_system) VALUES (?,?,?,?,?)", (name, json.dumps(value), unit, today.isoformat(), PROVIDER))
        written += 1
    return written


def run(db: Path, key_file: Path, *, raw_archive=None, client_factory=None, today: date | None = None,
        keychain: Callable[[], str] | None = None) -> dict[str, Any]:
    from .intervals import IntervalsClient
    api_key, athlete_id = load_key(key_file, keychain)
    client = (client_factory or IntervalsClient)(api_key)
    today = today or datetime.now().astimezone().date()
    fetched_at = datetime.now(timezone.utc).isoformat()
    connection = sqlite3.connect(db, timeout=30)
    try:
        connection.execute("PRAGMA busy_timeout=30000")
        connection.execute(REFERENCE_DDL)
        oldest, newest = window(connection, today)
        athlete = client.athlete(athlete_id)
        aid = str(athlete.get("id") or athlete_id)
        wellness = client.wellness(aid, oldest.isoformat(), newest.isoformat())
        activities = client.activities(aid, oldest.isoformat(), newest.isoformat())
        result: dict[str, Any] = {"oldest": oldest.isoformat(), "newest": newest.isoformat()}
        if raw_archive is not None:
            created = 0
            for category, payload in (("athlete", athlete), ("wellness", wellness), ("activities", activities)):
                data = _canonical(payload)
                digest = hashlib.sha256(data).hexdigest()
                _, made = raw_archive.store(f"intervals-icu/{digest[:2]}/{digest}.json", data, kind=f"intervals_icu_{category}",
                                            compress=True, meta={"category": category, "oldest": oldest.isoformat(),
                                                                 "newest": newest.isoformat()})
                created += made
            result["raw_archived"] = created
        with connection:
            result.update(ingest_wellness(connection, wellness if isinstance(wellness, list) else []))
            result.update(ingest_activities(connection, activities if isinstance(activities, list) else [], fetched_at))
            result["settings_changed"] = ingest_athlete(connection, athlete if isinstance(athlete, dict) else {}, today)
            connection.execute("INSERT INTO provider_sync_state(provider, category, state_json, updated_at) VALUES (?,?,?,?)"
                               " ON CONFLICT(provider, category) DO UPDATE SET state_json=excluded.state_json,"
                               " updated_at=excluded.updated_at",
                               (PROVIDER, "api_window", json.dumps({"oldest": oldest.isoformat(), "newest": newest.isoformat()}),
                                fetched_at))
        if result["activities_new"]:
            from .reconcile import reconcile_new
            reconciled = reconcile_new(connection)
            result.update({f"reconcile_{k}": v for k, v in reconciled.items()})
        if result["activities_new"] or result["wellness_values"]:
            from .hubanalytics.jobs import compute
            summary = compute(connection)["summary"]
            if summary.get("l2_error"):
                result["analytics_error"] = "l2:" + summary["l2_error"]
        return result
    finally:
        connection.close()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--db", type=Path, required=True)
    parser.add_argument("--key-file", type=Path, required=True)
    parser.add_argument("--raw-archive", type=Path)
    parser.add_argument("--status-file", type=Path)
    args = parser.parse_args(argv)
    from .hub_status import write_status_file
    status: dict[str, Any] = {"last_run_at": datetime.now(timezone.utc).isoformat(), "ok": True}
    code = 0
    try:
        from .intervals import IntervalsClient
        from .raw_archive import RawArchive
        raw = RawArchive(args.raw_archive) if args.raw_archive else None
        status.update(run(args.db, args.key_file, raw_archive=raw,
                          keychain=getattr(IntervalsClient, "key_from_keychain", None)))
    except NotConfigured as exc:
        status["skipped"] = f"not_configured:{exc}"
    except Exception as exc:
        category = getattr(exc, "category", None)
        status.update(ok=False, error=(f"intervals:{category}" if category else type(exc).__name__)[:120])
        code = 1
    if args.status_file:
        write_status_file(args.status_file, status)
    print(json.dumps({k: v for k, v in status.items() if k != "last_run_at"}, sort_keys=True))
    return code


if __name__ == "__main__":
    sys.exit(main())

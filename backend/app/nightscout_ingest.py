"""Copy CGM readings from the local Nightscout (127.0.0.1:1337) into the hub. launchd, every 5 min.

Why: the Ottai app uploads to Nightscout in real time, also while the iPhone is locked, whereas
HealthKit readings only reach the hub once the phone is unlocked. Both carry the same sensor; the
analytics merge them without duplicates (hubanalytics.features.merge_cgm_sources).

* Reads only (GET /api/v1/entries/sgv.json). The Nightscout API secret is read from its own env file
  (~/workstation/projects/nightscout/.nightscout-api-secret, API_SECRET=...), sent as its SHA-1 in the
  api-secret header, and never printed, logged or copied.
* Window: the last LOOKBACK_H hours on every run, so that readings backfilled after a disconnection are picked up
  (and further back to an hour before the newest stored one if the source was silent longer); the first run, 30 days.
* L0: each response that brings a reading not stored yet is kept byte-for-byte in the raw archive.
* New readings redo the stored glucose figures of their days (hubanalytics.cgm_refresh).
* L1: table cgm_readings, keyed by (source_system, Nightscout _id); existing rows are never changed.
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
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable

SOURCE = "nightscout"
LOOKBACK_H = 48
DDL = """
CREATE TABLE IF NOT EXISTS cgm_readings(
  source_system TEXT NOT NULL, source_record_id TEXT NOT NULL, t REAL NOT NULL, mg_dl REAL NOT NULL,
  device TEXT, direction TEXT, payload_sha256 TEXT NOT NULL, ingested_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
  PRIMARY KEY(source_system, source_record_id))
"""
DEFAULT_SECRET = Path.home() / "workstation/projects/nightscout/.nightscout-api-secret"


class NotConfigured(Exception):
    pass


def read_secret(path: Path) -> str:
    try:
        fd = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
    except FileNotFoundError:
        raise NotConfigured("secret_missing") from None
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or stat.S_IMODE(info.st_mode) & 0o077:
            raise NotConfigured("secret_unsafe_permissions")
        text = os.read(fd, 4096).decode()
    finally:
        os.close(fd)
    for line in text.splitlines():
        if line.startswith("API_SECRET="):
            value = line.split("=", 1)[1].strip().strip('"').strip("'")
            if value:
                return value
    raise NotConfigured("secret_incomplete")


def http_get_json(url: str, headers: dict[str, str]) -> Any:
    with urllib.request.urlopen(urllib.request.Request(url, headers=headers), timeout=30) as response:
        return json.loads(response.read(20_000_000))


def run(db: Path, *, secret_file: Path = DEFAULT_SECRET, base_url: str = "http://127.0.0.1:1337",
        raw_archive=None, fetch: Callable[[str, dict], Any] | None = None, now: datetime | None = None) -> dict[str, Any]:
    fetch = fetch or http_get_json          # looked up at call time (tests replace it)
    secret = read_secret(secret_file)
    now = now or datetime.now(timezone.utc)
    connection = sqlite3.connect(db, timeout=30)
    try:
        connection.execute("PRAGMA busy_timeout=30000")
        connection.execute(DDL)
        newest = connection.execute("SELECT MAX(t) FROM cgm_readings WHERE source_system=?", (SOURCE,)).fetchone()[0]
        since = min(now.timestamp() - LOOKBACK_H * 3600, newest - 3600) if newest else now.timestamp() - 30 * 86400
        query = urllib.parse.urlencode({"find[date][$gte]": int(since * 1000), "count": 20000})
        rows = fetch(f"{base_url.rstrip('/')}/api/v1/entries/sgv.json?{query}",
                     {"api-secret": hashlib.sha1(secret.encode()).hexdigest(), "Accept": "application/json"})
        if not isinstance(rows, list):
            raise RuntimeError("nightscout_bad_response")
        result: dict[str, Any] = {"since": datetime.fromtimestamp(since, timezone.utc).isoformat(), "fetched": len(rows)}
        payload = json.dumps(rows, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode()
        payload_sha = hashlib.sha256(payload).hexdigest()
        known = {r[0] for r in connection.execute("SELECT source_record_id FROM cgm_readings WHERE source_system=? AND t>=?",
                                                  (SOURCE, since - 86400))}
        unseen = any(isinstance(r, dict) and r.get("type", "sgv") == "sgv" and r.get("_id") and str(r["_id"]) not in known
                     for r in rows)
        if raw_archive is not None and rows and not unseen:
            result["raw_archived"] = 0
        elif raw_archive is not None and unseen:
            _, created = raw_archive.store(f"nightscout/{payload_sha[:2]}/{payload_sha}.json", payload,
                                           kind="nightscout_entries", compress=True, meta={"entries": len(rows)})
            result["raw_archived"] = int(created)
        new = skipped = 0
        arrived: list[float] = []
        with connection:
            for row in rows:
                if not isinstance(row, dict) or row.get("type", "sgv") != "sgv":
                    skipped += 1
                    continue
                rid, ms, sgv = row.get("_id"), row.get("date"), row.get("sgv")
                if not rid or not isinstance(ms, (int, float)) or isinstance(sgv, bool) or not isinstance(sgv, (int, float)):
                    skipped += 1
                    continue
                cur = connection.execute(
                    "INSERT OR IGNORE INTO cgm_readings(source_system, source_record_id, t, mg_dl, device, direction,"
                    " payload_sha256) VALUES (?,?,?,?,?,?,?)",
                    (SOURCE, str(rid), ms / 1000.0, float(sgv), str(row.get("device") or "unknown")[:60],
                     str(row.get("direction") or "")[:30] or None, payload_sha))
                new += cur.rowcount
                if cur.rowcount:
                    arrived.append(ms / 1000.0)
        newest = connection.execute("SELECT MAX(t) FROM cgm_readings WHERE source_system=?", (SOURCE,)).fetchone()[0]
        if arrived:
            try:
                from .hubanalytics import cgm_refresh
                days, rides = cgm_refresh.affected(connection, arrived, now.astimezone(timezone(timedelta(hours=8))).date())
                result["refreshed"] = {**cgm_refresh.run(db, days), "rides_touched": rides}
            except Exception as error:                  # the readings are stored; the next full computation catches up
                result["refresh_error"] = type(error).__name__
        result.update(new=new, skipped=skipped,
                      newest_reading_at=None if newest is None else datetime.fromtimestamp(newest, timezone.utc).isoformat())
        return result
    finally:
        connection.close()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--db", type=Path, required=True)
    parser.add_argument("--secret-file", type=Path, default=DEFAULT_SECRET)
    parser.add_argument("--raw-archive", type=Path)
    parser.add_argument("--status-file", type=Path)
    args = parser.parse_args(argv)
    from .hub_status import write_status_file
    from .raw_archive import RawArchive
    status: dict[str, Any] = {"last_run_at": datetime.now(timezone.utc).isoformat(), "ok": True}
    code = 0
    try:
        status.update(run(args.db, secret_file=args.secret_file,
                          raw_archive=RawArchive(args.raw_archive) if args.raw_archive else None))
    except NotConfigured as exc:
        status["skipped"] = f"not_configured:{exc}"
    except Exception as exc:  # value-free failure code; never the secret
        status.update(ok=False, error=(str(exc) if isinstance(exc, RuntimeError) else type(exc).__name__)[:120])
        code = 1
    if args.status_file:
        write_status_file(args.status_file, status)
    print(json.dumps({k: v for k, v in status.items() if k != "last_run_at"}, sort_keys=True))
    return code


if __name__ == "__main__":
    sys.exit(main())

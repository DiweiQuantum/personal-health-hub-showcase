"""Nightly archive job: local raw manifest, normalized CSVs and encrypted exports to Dropbox.

Follows archive/archive-conventions-20261110.md: Dropbox holds raw archives only in
encrypted form here (raw batches and FIT files can contain glucose series and GPS),
low-sensitivity normalized CSVs, manifests, and encrypted database backups. File names
carry only dates, types, numbers and stable IDs.

Encryption uses age (https://age-encryption.org) to a public recipient; the private
identity stays on the Mac mini (and in the user's password manager), so anyone with
age can decrypt with the identity. Each encrypted file is decrypted again right after
writing and checked.

Steps (each is idempotent):
  1. raw/manifests/raw-manifest-YYYYMMDD.json   sha256 of every stored raw object
  2. <dropbox>/normalized/hub/*.csv             rewritten only when content changes
  3. <dropbox>/backups-encrypted/raw/hub-raw-<UTC>.tar.age   raw objects not yet exported
  4. <dropbox>/backups-encrypted/db/health-hub-YYYYMMDD.sqlite3.gz.age   daily, keep 14
     (the newest local gzip snapshot, encrypted as-is; restore = age -d | gunzip.
      Older weekly exports named .sqlite3.age are plain SQLite and count toward the 14.)
  5. <dropbox>/manifests/hub-export-YYYYMMDD.json   what this run wrote, with sha256
If the Dropbox archive directory is unavailable (external volume not mounted), steps
2-5 are skipped and the status says so.
"""
from __future__ import annotations

import argparse
import csv
import hashlib
import io
import json
import os
import sqlite3
import subprocess
import sys
import tarfile
import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

DB_KEEP = 14
DB_INTERVAL = timedelta(hours=20)


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for block in iter(lambda: handle.read(1 << 20), b""):
            digest.update(block)
    return digest.hexdigest()


def atomic_write(path: Path, data: bytes, mode: int = 0o600) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.")
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(data); handle.flush(); os.fsync(handle.fileno())
        os.chmod(tmp, mode)
        os.replace(tmp, path)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise


def raw_objects(raw_root: Path) -> list[Path]:
    skip = {"ledger", "manifests"}
    return sorted(p for p in raw_root.rglob("*") if p.is_file() and not p.name.startswith(".")
                  and p.relative_to(raw_root).parts[0] not in skip)


def write_local_manifest(raw_root: Path, today: str) -> dict[str, Any]:
    items = [{"path": str(p.relative_to(raw_root)), "stored_sha256": sha256_file(p), "stored_bytes": p.stat().st_size}
             for p in raw_objects(raw_root)]
    body = json.dumps({"generated_at": datetime.now(timezone.utc).isoformat(), "objects": items}, indent=1, sort_keys=True).encode()
    atomic_write(raw_root / "manifests" / f"raw-manifest-{today}.json", body)
    return {"objects": len(items), "bytes": sum(i["stored_bytes"] for i in items)}


# --- normalized CSVs ------------------------------------------------------------------

def _csv(rows: list[list[Any]], header: list[str]) -> bytes:
    buffer = io.StringIO()
    writer = csv.writer(buffer, lineterminator="\n")
    writer.writerow(header)
    writer.writerows(rows)
    return buffer.getvalue().encode()


def normalized_exports(connection: sqlite3.Connection) -> dict[str, bytes]:
    from .reconcile import canonical_activities
    sessions = canonical_activities(connection)
    connection.row_factory = None
    out = {}
    fields = ["date_local", "activity_type", "duration_s", "distance_m", "elevation_gain_m", "average_hr_bpm",
              "max_hr_bpm", "average_power_w", "normalized_power_w", "average_cadence_rpm", "source_system", "members", "flags"]
    out["activities/canonical-sessions.csv"] = _csv(
        [[s.get(f) if f != "flags" else ";".join(s["flags"]) for f in fields] for s in sessions], fields)
    try:
        load = connection.execute("SELECT date_local, sessions, sessions_with_load, round(trimp,1), round(ctl,1), round(atl,1),"
                                  " round(tsb,1), algorithm_version FROM derived_daily_load ORDER BY date_local").fetchall()
    except sqlite3.OperationalError:
        load = []
    out["fitness/training-load-daily.csv"] = _csv([list(r) for r in load],
                                                  ["date_local", "sessions", "sessions_with_load", "trimp", "ctl", "atl", "tsb", "algorithm_version"])
    wellness = connection.execute("SELECT date_local, metric_name, value, unit, source_system FROM wellness_daily"
                                  " ORDER BY date_local, metric_name").fetchall()
    out["wellness/wellness-daily.csv"] = _csv([list(r) for r in wellness], ["date_local", "metric", "value", "unit", "source_system"])
    out.update(derived_exports(connection))
    return out


# L2 tables; glucose columns stay out of plaintext Dropbox exports (they live in the encrypted DB backup)
DERIVED_EXPORTS = {
    "derived/daily-summary.csv": ("derived_daily_health", "date_local",
        ["date_local", "sessions", "trimp", "ctl", "atl", "tsb", "resting_hr", "sleeping_hr", "hrv_sdnn_ms",
         "hrv_rmssd_ms", "sleep_s", "sleep_deep_s", "sleep_rem_s", "sleep_score", "steps", "active_kcal", "spo2_pct",
         "respiration_rpm", "vo2max", "weight_kg", "algorithm_version"]),
    "derived/session-features.csv": ("derived_session_features", "date_local, start_time_utc",
        ["date_local", "sport", "activity_type", "duration_s", "distance_m", "elevation_gain_m", "avg_hr", "max_hr",
         "trimp_banister", "edwards_trimp", "zone_s_json", "avg_power_w", "np_w", "mmp_json", "efficiency_factor",
         "ef_basis", "decoupling_pct", "intensity_factor", "tss", "algorithm_version"]),
    "derived/weekly-summary.csv": ("derived_period_summary WHERE period_type='week'", "period_start",
        ["period_start", "period_end", "complete", "sessions", "duration_s", "distance_m", "elevation_gain_m", "trimp",
         "edwards_trimp", "tss", "monotony", "strain", "ctl_end", "atl_end", "tsb_end", "resting_hr_mean",
         "hrv_sdnn_mean", "hrv_rmssd_mean", "sleep_s_mean", "steps_mean", "by_sport_json", "algorithm_version"]),
    "derived/monthly-summary.csv": ("derived_period_summary WHERE period_type='month'", "period_start",
        ["period_start", "period_end", "complete", "sessions", "duration_s", "distance_m", "elevation_gain_m", "trimp",
         "edwards_trimp", "tss", "ctl_end", "atl_end", "tsb_end", "resting_hr_mean", "hrv_sdnn_mean",
         "hrv_rmssd_mean", "sleep_s_mean", "steps_mean", "by_sport_json", "algorithm_version"]),
}


def derived_exports(connection: sqlite3.Connection) -> dict[str, bytes]:
    out = {}
    for rel, (source, order, columns) in DERIVED_EXPORTS.items():
        try:
            rows = connection.execute(f"SELECT {', '.join(columns)} FROM {source} ORDER BY {order}").fetchall()
        except sqlite3.OperationalError:
            continue
        rounded = [[round(v, 3) if isinstance(v, float) else v for v in r] for r in rows]
        out[rel] = _csv(rounded, [c[:-5] if c.endswith("_json") else c for c in columns])
    return out


# --- encryption -----------------------------------------------------------------------

def age_encrypt(age: str, recipient: str, data_stream, out_path: Path) -> None:
    out_path.parent.mkdir(parents=True, exist_ok=True)
    tmp = out_path.with_name(f".{out_path.name}.tmp")
    try:
        with tmp.open("wb") as sink:
            proc = subprocess.run([age, "-r", recipient], stdin=data_stream, stdout=sink, stderr=subprocess.PIPE, check=False)
        if proc.returncode != 0:
            raise RuntimeError("age_encrypt_failed")
        os.chmod(tmp, 0o600)
        os.replace(tmp, out_path)
    finally:
        tmp.unlink(missing_ok=True)


def age_decrypt_sha256(age: str, identity: Path, encrypted: Path) -> str:
    proc = subprocess.Popen([age, "-d", "-i", str(identity), str(encrypted)], stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
    digest = hashlib.sha256()
    assert proc.stdout is not None
    for block in iter(lambda: proc.stdout.read(1 << 20), b""):
        digest.update(block)
    if proc.wait() != 0:
        raise RuntimeError("age_decrypt_failed")
    return digest.hexdigest()


def export_raw(raw_root: Path, dropbox: Path, state_path: Path, age: str, recipient: str, identity: Path,
               stamp: str) -> dict[str, Any]:
    state = json.loads(state_path.read_text()) if state_path.exists() else {"exported": {}}
    exported: dict[str, str] = state["exported"]
    pending = []
    for path in raw_objects(raw_root):
        rel = str(path.relative_to(raw_root))
        digest = sha256_file(path)
        if exported.get(rel) != digest:
            pending.append((path, rel, digest))
    if not pending:
        return {"new_objects": 0}
    with tempfile.TemporaryFile() as plain:
        with tarfile.open(fileobj=plain, mode="w", format=tarfile.PAX_FORMAT) as tar:
            for path, rel, _ in pending:
                info = tar.gettarinfo(str(path), arcname=rel)
                info.uid = info.gid = 0; info.uname = info.gname = ""; info.mode = 0o600
                with path.open("rb") as handle:
                    tar.addfile(info, handle)
        plain.flush(); plain.seek(0)
        hasher = hashlib.sha256()
        for block in iter(lambda: plain.read(1 << 20), b""):
            hasher.update(block)
        plain_sha = hasher.hexdigest(); plain.seek(0)
        target = dropbox / "backups-encrypted" / "raw" / f"hub-raw-{stamp}.tar.age"
        age_encrypt(age, recipient, plain, target)
    if age_decrypt_sha256(age, identity, target) != plain_sha:
        target.unlink(missing_ok=True)
        raise RuntimeError("raw_export_verification_failed")
    for _, rel, digest in pending:
        exported[rel] = digest
    atomic_write(state_path, json.dumps(state, sort_keys=True).encode())
    return {"new_objects": len(pending), "file": str(target.relative_to(dropbox)), "sha256": sha256_file(target),
            "bytes": target.stat().st_size, "plain_sha256": plain_sha}


def export_db(backups: Path, dropbox: Path, age: str, recipient: str, identity: Path, now: datetime) -> dict[str, Any]:
    target_dir = dropbox / "backups-encrypted" / "db"
    by_age = lambda p: p.stat().st_mtime  # noqa: E731
    existing = sorted(target_dir.glob("health-hub-*.age"), key=by_age) if target_dir.exists() else []
    if existing and now - datetime.fromtimestamp(existing[-1].stat().st_mtime, timezone.utc) < DB_INTERVAL:
        return {"skipped": "not_due"}
    snapshots = sorted([*backups.glob("health-hub-*.sqlite3"), *backups.glob("health-hub-*.sqlite3.gz")], key=by_age)
    if not snapshots:
        return {"skipped": "no_local_backup"}
    source = snapshots[-1]
    source_sha = sha256_file(source)
    suffix = ".sqlite3.gz.age" if source.name.endswith(".gz") else ".sqlite3.age"
    target = target_dir / f"health-hub-{now:%Y%m%d}{suffix}"
    with source.open("rb") as stream:
        age_encrypt(age, recipient, stream, target)
    if age_decrypt_sha256(age, identity, target) != source_sha:
        target.unlink(missing_ok=True)
        raise RuntimeError("db_export_verification_failed")
    removed = 0
    for old in sorted(target_dir.glob("health-hub-*.age"), key=by_age)[:-DB_KEEP]:
        old.unlink(); removed += 1
    return {"file": str(target.relative_to(dropbox)), "source": source.name, "plain_sha256": source_sha,
            "sha256": sha256_file(target), "bytes": target.stat().st_size, "pruned": removed}


def run(args: argparse.Namespace) -> dict[str, Any]:
    now = datetime.now(timezone.utc)
    today, stamp = f"{now:%Y%m%d}", f"{now:%Y%m%dT%H%M%SZ}"
    result: dict[str, Any] = {"last_run_at": now.isoformat(), "ok": True}
    result["local_manifest"] = write_local_manifest(args.raw_root, today)
    dropbox = args.dropbox_archive
    if not (dropbox.is_dir() and os.access(dropbox, os.W_OK)):
        result["dropbox_available"] = False
        return result
    result["dropbox_available"] = True
    written = []
    connection = sqlite3.connect(f"file:{args.db}?mode=ro", uri=True, timeout=30)
    try:
        csv_changed = 0
        for rel, data in normalized_exports(connection).items():
            target = dropbox / "normalized" / "hub" / rel
            if not target.exists() or target.read_bytes() != data:
                atomic_write(target, data, mode=0o600); csv_changed += 1
            written.append({"file": str(target.relative_to(dropbox)), "sha256": hashlib.sha256(data).hexdigest(), "bytes": len(data)})
        result["normalized_changed"] = csv_changed
    finally:
        connection.close()
    recipient = args.recipient_file.read_text().strip()
    result["raw_export"] = export_raw(args.raw_root, dropbox, args.export_state, args.age, recipient, args.identity, stamp)
    if result["raw_export"].get("file"):
        written.append({k: result["raw_export"][k] for k in ("file", "sha256", "bytes")})
    result["db_export"] = export_db(args.backups, dropbox, args.age, recipient, args.identity, now)
    if result["db_export"].get("file"):
        written.append({k: result["db_export"][k] for k in ("file", "sha256", "bytes")})
    manifest = {"generated_at": now.isoformat(), "age_recipient": recipient, "files": written,
                "raw_export": result["raw_export"], "db_export": result["db_export"]}
    atomic_write(dropbox / "manifests" / f"hub-export-{today}.json", json.dumps(manifest, indent=1, sort_keys=True).encode())
    return result


def main(argv: list[str] | None = None) -> int:
    hub = Path.home() / "Library/Application Support/PersonalHealthHub/hub"
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--db", type=Path, default=hub / "state" / "health-hub.sqlite3")
    parser.add_argument("--raw-root", type=Path, default=hub / "raw")
    parser.add_argument("--backups", type=Path, default=hub / "backups")
    parser.add_argument("--dropbox-archive", type=Path, required=True)
    parser.add_argument("--recipient-file", type=Path, default=hub / "archive-age-recipient.txt")
    parser.add_argument("--identity", type=Path, default=hub / "secrets" / "archive-age-identity.txt")
    parser.add_argument("--export-state", type=Path, default=hub / "state" / "archive-export-state.json")
    parser.add_argument("--age", default="/opt/homebrew/bin/age")
    parser.add_argument("--status-file", type=Path)
    args = parser.parse_args(argv)
    try:
        result = run(args)
    except Exception as exc:
        result = {"last_run_at": datetime.now(timezone.utc).isoformat(), "ok": False,
                  "error": type(exc).__name__, "detail": str(exc)[:120]}
    if args.status_file:
        from .hub_status import write_status_file
        write_status_file(args.status_file, result)
    print(json.dumps(result, sort_keys=True), flush=True)
    return 0 if result.get("ok") else 1


if __name__ == "__main__":
    sys.exit(main())

"""L0 raw layer: append-only, content-addressed archive of every source file as received.

Layout under the archive root (hub/raw on the Mac mini, mode 0700):
  healthkit-raw/<sha[:2]>/<sha256>.json.gz   exact payload bytes of each accepted raw batch
  garmin-fit/YYYY/<YYYY-MM-DD_HHMMSS>_<typeKey>_<km>km_<activityId>.fit
  ledger/YYYY-MM.jsonl                       one line per stored object (append-only)

Rules: a stored object is never modified or deleted by code. Writing an existing path
with identical content is a no-op; with different content it raises. Every write is
atomic (temp file + fsync + rename). sha256 in the ledger is of the original
(uncompressed) bytes.
"""
from __future__ import annotations

import gzip
import hashlib
import json
import os
import re
import tempfile
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

_LOCK = threading.Lock()


class RawArchiveConflict(Exception):
    """An archive path already holds different content."""


def sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _atomic_write(path: Path, data: bytes) -> None:
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.")
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        os.chmod(tmp, 0o600)
        os.replace(tmp, path)
        dir_fd = os.open(path.parent, os.O_RDONLY)
        try:
            os.fsync(dir_fd)
        finally:
            os.close(dir_fd)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise


def _stored_original_sha(path: Path) -> str:
    data = path.read_bytes()
    return sha256(gzip.decompress(data) if path.suffix == ".gz" else data)


class RawArchive:
    def __init__(self, root: Path):
        self.root = Path(root)

    @classmethod
    def from_environment(cls) -> "RawArchive | None":
        value = os.environ.get("PERSONAL_HEALTH_HUB_RAW_ARCHIVE_DIR")
        return cls(Path(value)) if value else None

    def _ledger(self, entry: dict[str, Any]) -> None:
        now = datetime.now(timezone.utc)
        path = self.root / "ledger" / f"{now:%Y-%m}.jsonl"
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        line = json.dumps({"stored_at": now.isoformat(), **entry}, sort_keys=True, separators=(",", ":")) + "\n"
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
        try:
            os.write(fd, line.encode())
            os.fsync(fd)
        finally:
            os.close(fd)

    def store(self, relative: str, data: bytes, *, kind: str, compress: bool,
              meta: dict[str, Any] | None = None) -> tuple[Path, bool]:
        """Store bytes at root/relative (+.gz). Returns (path, created)."""
        digest = sha256(data)
        path = self.root / (relative + (".gz" if compress else ""))
        with _LOCK:
            if path.exists():
                if _stored_original_sha(path) != digest:
                    raise RawArchiveConflict(relative)
                return path, False
            blob = gzip.compress(data, compresslevel=6, mtime=0) if compress else data
            _atomic_write(path, blob)
            self._ledger({"kind": kind, "path": str(path.relative_to(self.root)), "sha256": digest,
                          "bytes": len(data), "stored_bytes": len(blob), **(meta or {})})
            return path, True

    # --- source-specific helpers ---------------------------------------------------

    def store_healthkit_batch(self, payload: bytes, *, request_id: str, records: int) -> tuple[Path, bool]:
        digest = sha256(payload)
        return self.store(f"healthkit-raw/{digest[:2]}/{digest}.json", payload, kind="healthkit_raw_batch",
                          compress=True, meta={"request_id": request_id, "records": records})

    def store_garmin_fit(self, data: bytes, *, start_local: str | None, type_key: str | None,
                         distance_m: float | None, activity_id: str) -> tuple[Path, bool]:
        return self.store(garmin_fit_relative(start_local, type_key, distance_m, activity_id), data,
                          kind="garmin_fit", compress=False, meta={"activity_id": activity_id})


def _distance_label(distance_m: float | None) -> str:
    if distance_m is None:
        return "0km"
    km = round(distance_m / 1000.0, 1)
    return f"{int(km)}km" if km == int(km) else f"{km}km"


def garmin_fit_relative(start_local: str | None, type_key: str | None, distance_m: float | None,
                        activity_id: str) -> str:
    """archive-conventions-20261110: YYYY-MM-DD_HHMMSS_<typeKey>_<distanceKm>km_<activityId>.fit

    Only date, type, number and stable ID; never place names, routes or titles."""
    stamp = re.sub(r"[^0-9]", "", start_local or "")[:14]
    if len(stamp) == 14:
        day, time = f"{stamp[0:4]}-{stamp[4:6]}-{stamp[6:8]}", stamp[8:14]
    else:
        day, time = "unknown-date", "000000"
    safe_type = re.sub(r"[^a-z0-9_]", "", (type_key or "unknown").lower()) or "unknown"
    safe_id = re.sub(r"[^0-9A-Za-z_-]", "", activity_id) or "unknown"
    year = day[:4] if day[:4].isdigit() else "unknown"
    return f"garmin-fit/{year}/{day}_{time}_{safe_type}_{_distance_label(distance_m)}_{safe_id}.fit"

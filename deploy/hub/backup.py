#!/usr/bin/python3
"""Daily online backup of the PHH hub database, with integrity check and retention.

- Daily snapshot: hub/backups/health-hub-<UTC stamp>.sqlite3.gz (mode 0600). Retention: the newest
  snapshot of each UTC day, for the 7 newest days (several runs on one day keep only the last).
  gzip is lossless: the snapshot is integrity-checked, compressed, then decompressed again and
  its SHA-256 compared with the uncompressed snapshot before the plain copy is removed.
  Restore: gunzip -c health-hub-<stamp>.sqlite3.gz > health-hub.sqlite3
  Older uncompressed health-hub-*.sqlite3 snapshots count the same way.
- `backup.py --predeploy`: snapshot before a deploy, named health-hub-predeploy-<stamp>.sqlite3.gz;
  the newest 3 are kept and they never push daily snapshots out (2026-11-23).
- The nightly archive job encrypts the newest snapshot to Dropbox (daily, keep 14).
- Startup snapshots the app writes next to the DB (state/*.backup-*.sqlite3): keep newest 2.
- Only files matching those exact name patterns are ever deleted.
- Prints one summary line (no data values); exit 1 if the backup fails.
"""
import gzip
import hashlib
import os
import re
import shutil
import sqlite3
import sys
from datetime import datetime, timezone
from pathlib import Path

KEEP_DAYS = 7
KEEP_PREDEPLOY = 3
KEEP_STARTUP = 2
STAMP = re.compile(r'^health-hub-(\d{8})T')

hub = Path.home() / 'Library/Application Support/PersonalHealthHub/hub'
db = hub / 'state' / 'health-hub.sqlite3'
backups = hub / 'backups'


def write_status(**fields):
    """Value-free run status for GET /api/hub/status (state/status/backup.json)."""
    import json
    import tempfile
    status = hub / 'state' / 'status'
    status.mkdir(mode=0o700, exist_ok=True)
    payload = {'last_run_at': datetime.now(timezone.utc).isoformat(), **fields}
    fd, tmp = tempfile.mkstemp(dir=status, prefix='.backup.json.')
    with os.fdopen(fd, 'w') as handle:
        json.dump(payload, handle, sort_keys=True)
    os.replace(tmp, status / 'backup.json')


def sha256_stream(handle):
    digest = hashlib.sha256()
    for block in iter(lambda: handle.read(1 << 20), b''):
        digest.update(block)
    return digest.hexdigest()


def compress_verified(plain: Path) -> Path:
    """plain -> plain.gz; the .gz must decompress to exactly the same bytes."""
    packed = Path(f'{plain}.gz')
    fd = os.open(packed, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    try:
        with plain.open('rb') as src, os.fdopen(fd, 'wb') as raw, \
                gzip.GzipFile(filename='', mode='wb', fileobj=raw, compresslevel=1, mtime=0) as out:
            shutil.copyfileobj(src, out, 1 << 20)
        with plain.open('rb') as src:
            want = sha256_stream(src)
        with gzip.open(packed, 'rb') as src:
            got = sha256_stream(src)
        if got != want:
            raise RuntimeError('gzip_verify_failed')
        with packed.open('rb') as fh:
            os.fsync(fh.fileno())
    except BaseException:
        packed.unlink(missing_ok=True)
        raise
    plain.unlink()
    return packed


def prune(paths, keep):
    removed = 0
    for old in sorted(paths, key=lambda p: p.stat().st_mtime, reverse=True)[keep:]:
        for sidecar in (old, Path(f'{old}-wal'), Path(f'{old}-shm')):
            sidecar.unlink(missing_ok=True)
        removed += 1
    return removed


def _remove(old: Path) -> None:
    for sidecar in (old, Path(f'{old}-wal'), Path(f'{old}-shm')):
        sidecar.unlink(missing_ok=True)


def prune_daily(paths, keep_days):
    """Keep the newest snapshot of each day for the newest keep_days days; remove the rest."""
    def day(p):
        m = STAMP.match(p.name)
        return m.group(1) if m else datetime.fromtimestamp(p.stat().st_mtime, timezone.utc).strftime('%Y%m%d')
    newest_per_day = {}
    for p in sorted(paths, key=lambda p: p.stat().st_mtime):
        newest_per_day[day(p)] = p
    keep = {newest_per_day[d] for d in sorted(newest_per_day)[-keep_days:]}
    removed = 0
    for p in paths:
        if p not in keep:
            _remove(p)
            removed += 1
    return removed


def main(argv=None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    predeploy = '--predeploy' in argv
    os.umask(0o077)
    stamp = datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%SZ')
    target = backups / (f'health-hub-predeploy-{stamp}.sqlite3' if predeploy else f'health-hub-{stamp}.sqlite3')
    fd = os.open(target, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    os.close(fd)
    try:
        source = sqlite3.connect(f'file:{db}?mode=ro', uri=True, timeout=30)
        dest = sqlite3.connect(target)
        try:
            source.backup(dest)
        finally:
            dest.close()
            source.close()
        # The copied header keeps WAL mode; reopen and switch so the snapshot is a
        # single self-contained file (no -wal/-shm sidecars).
        dest = sqlite3.connect(target)
        try:
            mode = dest.execute('PRAGMA journal_mode=DELETE').fetchone()[0]
            check = dest.execute('PRAGMA integrity_check').fetchone()[0]
            activities = dest.execute('SELECT COUNT(*) FROM activities').fetchone()[0]
        finally:
            dest.close()
        if mode != 'delete':
            raise RuntimeError('journal_mode_not_delete')
        if check != 'ok':
            raise RuntimeError('integrity_check_failed')
        if Path(f'{target}-wal').exists():
            raise RuntimeError('wal_left_behind')
        # With journal_mode=delete and no open connection, a leftover -shm is unused.
        Path(f'{target}-shm').unlink(missing_ok=True)
        plain_mb = target.stat().st_size / 1_048_576
        packed = compress_verified(target)
    except Exception as exc:
        for leftover in (target, Path(f'{target}.gz'), Path(f'{target}-wal'), Path(f'{target}-shm')):
            leftover.unlink(missing_ok=True)
        print(f'{stamp} BACKUP_FAILED {type(exc).__name__}', flush=True)
        write_status(ok=False, error=type(exc).__name__)
        return 1
    daily = [p for p in [*backups.glob('health-hub-*.sqlite3'), *backups.glob('health-hub-*.sqlite3.gz')]
             if not p.name.startswith('health-hub-predeploy-')]
    daily_removed = prune_daily(daily, KEEP_DAYS)
    predeploy_removed = prune(list(backups.glob('health-hub-predeploy-*.sqlite3.gz')), KEEP_PREDEPLOY)
    startup_removed = prune(list((hub / 'state').glob('health-hub.sqlite3.backup-*.sqlite3')), KEEP_STARTUP)
    size_mb = packed.stat().st_size / 1_048_576
    write_status(ok=True, snapshot=packed.name, activities=activities)
    print(f'{stamp} BACKUP_OK {packed.name} {size_mb:.0f}MB (plain {plain_mb:.0f}MB) gzip_verified=ok '
          f'integrity=ok activities={activities} '
          f'pruned_daily={daily_removed} pruned_predeploy={predeploy_removed} pruned_startup={startup_removed}', flush=True)
    return 0


if __name__ == '__main__':
    sys.exit(main())

#!/usr/bin/python3
"""Start the Personal Health Hub production service (127.0.0.1:18500).

Layout (all under ~/Library/Application Support/PersonalHealthHub/hub, mode 0700):
  current -> releases/<commit>   backend code, switch the link to roll back
  venv/                          pinned runtime (requirements-hub.lock)
  state/health-hub.sqlite3       hub database (startup backups land next to it)
  secrets/origin-token           X-HealthKit-Token value (iPhone ingestion), mode 0600, never logged
  secrets/read-token             Bearer token for the read API (/api/*), mode 0600, never logged
  raw/                           L0 raw archive (append-only); see app/raw_archive.py
"""
import os
import stat
import sys
from pathlib import Path

os.umask(0o077)
hub = Path.home() / 'Library/Application Support/PersonalHealthHub/hub'
state = hub / 'state'
token_file = hub / 'secrets' / 'origin-token'
read_token_file = hub / 'secrets' / 'read-token'
release = (hub / 'current').resolve()


def owner_only_dir(path: Path) -> None:
    info = path.stat()
    if info.st_uid != os.getuid() or stat.S_IMODE(info.st_mode) != 0o700:
        raise ValueError('unsafe directory')


def read_token(token_file: Path) -> str:
    fd = os.open(token_file, os.O_RDONLY | getattr(os, 'O_NOFOLLOW', 0))
    try:
        info = os.fstat(fd)
        if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid()
                or stat.S_IMODE(info.st_mode) != 0o600):
            raise ValueError('unsafe token file')
        raw = os.read(fd, 8193)
    finally:
        os.close(fd)
    if not raw or len(raw) > 8192:
        raise ValueError('invalid token file')
    token = raw.decode('ascii').strip()
    if len(token) < 32 or any(ord(c) < 33 or ord(c) > 126 for c in token):
        raise ValueError('invalid token format')
    return token


try:
    for directory in (hub, state, hub / 'secrets'):
        owner_only_dir(directory)
    if not (release / 'backend' / 'app' / 'main.py').is_file():
        raise ValueError('missing release')
    env = {
        'HOME': str(Path.home()),
        'PATH': '/usr/bin:/bin:/usr/sbin:/sbin',
        'HEALTHKIT_INGESTION_TOKEN': read_token(token_file),
        'PERSONAL_HEALTH_HUB_READ_TOKEN': read_token(read_token_file),
        'PERSONAL_HEALTH_HUB_DB': str(state / 'health-hub.sqlite3'),
        'PERSONAL_HEALTH_HUB_ENABLE_RAW': '1',
        'PERSONAL_HEALTH_HUB_STATUS_DIR': str(state / 'status'),
        'PERSONAL_HEALTH_HUB_RAW_ARCHIVE_DIR': str(hub / 'raw'),
        'PERSONAL_HEALTH_HUB_GARMIN_ROOT': str(Path.home() / 'Library/Application Support/GarminTraining/app/Dropbox/Riding and Training/GarminTraining'),
        'PYTHONDONTWRITEBYTECODE': '1',
        'PYTHONUNBUFFERED': '1',
    }
    # launchd starts agents with a soft limit of 256 open files; per-thread SQLite read connections
    # (3 files each) plus sockets exceed that under parallel page loads (2026-11-23).
    import resource
    soft, hard = resource.getrlimit(resource.RLIMIT_NOFILE)
    want = 4096 if hard == resource.RLIM_INFINITY else min(4096, hard)
    if soft < want:
        resource.setrlimit(resource.RLIMIT_NOFILE, (want, hard))
    os.chdir(release)
    python = str(hub / 'venv' / 'bin' / 'python')
    os.execve(python, [python, '-m', 'uvicorn', 'app.main:app',
                       '--app-dir', str(release / 'backend'),
                       '--host', '127.0.0.1', '--port', '18500',
                       '--no-access-log'], env)
except (OSError, ValueError, UnicodeError):
    print('PHH hub startup failed: safety or runtime check', file=sys.stderr)
    sys.exit(2)

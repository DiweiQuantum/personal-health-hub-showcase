"""deploy/hub/backup.py (2026-11-23): gzip snapshots are lossless and retention is bounded.

Runs the script in a subprocess with HOME pointed at a temp dir, so it never touches the real hub.
"""
import gzip
import json
import os
import sqlite3
import subprocess
import sys
import time
from pathlib import Path

SCRIPT = Path(__file__).resolve().parents[1] / "deploy" / "hub" / "backup.py"


def make_hub(tmp_path: Path) -> Path:
    hub = tmp_path / "Library/Application Support/PersonalHealthHub/hub"
    (hub / "state").mkdir(parents=True); (hub / "backups").mkdir()
    con = sqlite3.connect(hub / "state" / "health-hub.sqlite3")
    con.execute("PRAGMA journal_mode=WAL")
    con.execute("CREATE TABLE activities(id INTEGER PRIMARY KEY, note TEXT)")
    con.executemany("INSERT INTO activities(note) VALUES (?)", [(f"row {i} " * 20,) for i in range(500)])
    con.commit(); con.close()
    return hub


def run(tmp_path: Path, *args) -> subprocess.CompletedProcess:
    env = {**os.environ, "HOME": str(tmp_path)}
    return subprocess.run([sys.executable, str(SCRIPT), *args], env=env, capture_output=True, text=True, timeout=60)


def test_snapshot_is_gzip_and_decompresses_to_a_valid_database(tmp_path):
    hub = make_hub(tmp_path)
    r = run(tmp_path)
    assert r.returncode == 0, r.stdout + r.stderr
    assert "BACKUP_OK" in r.stdout and "gzip_verified=ok" in r.stdout
    files = sorted(p.name for p in (hub / "backups").iterdir())
    assert len(files) == 1 and files[0].endswith(".sqlite3.gz")
    plain = tmp_path / "restored.sqlite3"
    plain.write_bytes(gzip.decompress((hub / "backups" / files[0]).read_bytes()))
    con = sqlite3.connect(plain)
    assert con.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
    assert con.execute("SELECT COUNT(*) FROM activities").fetchone()[0] == 500
    con.close()
    assert (hub / "backups" / files[0]).stat().st_mode & 0o777 == 0o600
    status = json.loads((hub / "state" / "status" / "backup.json").read_text())
    assert status["ok"] and status["snapshot"] == files[0]


def test_retention_keeps_one_per_day_for_seven_days_and_two_startup(tmp_path):
    hub = make_hub(tmp_path)
    old = time.time() - 30 * 86400
    names = []
    for d in range(1, 10):                       # 9 older days, 2 snapshots each (plain and gz mixed)
        for h, ext in ((1, ".sqlite3"), (5, ".sqlite3.gz")):
            p = hub / "backups" / f"health-hub-202610{d:02d}T0{h}0000Z{ext}"; p.write_bytes(b"x")
            t = old + d * 86400 + h * 3600
            os.utime(p, (t, t)); names.append(p.name)
    for i in range(4):
        p = hub / "state" / f"health-hub.sqlite3.backup-2026111{i}.sqlite3"; p.write_bytes(b"x")
        os.utime(p, (old + i, old + i))
    keep_me = hub / "backups" / "unrelated.txt"; keep_me.write_text("keep")
    r = run(tmp_path)
    assert r.returncode == 0, r.stdout + r.stderr
    daily = sorted(p.name for p in (hub / "backups").glob("health-hub-*"))
    assert len(daily) == 7                        # today's new snapshot + newest of 6 older days
    assert "health-hub-20261009T050000Z.sqlite3.gz" in daily and "health-hub-20261009T010000Z.sqlite3" not in daily
    assert "health-hub-20261004T050000Z.sqlite3.gz" in daily and not any("20261003" in n for n in daily)
    assert keep_me.exists()
    assert len(list((hub / "state").glob("health-hub.sqlite3.backup-*.sqlite3"))) == 2


def test_predeploy_snapshots_never_push_out_daily_ones(tmp_path):
    hub = make_hub(tmp_path)
    old = time.time() - 30 * 86400
    for d in range(1, 8):
        p = hub / "backups" / f"health-hub-202610{d:02d}T030000Z.sqlite3.gz"; p.write_bytes(b"x")
        os.utime(p, (old + d * 86400, old + d * 86400))
    for _ in range(5):
        r = run(tmp_path, "--predeploy")
        assert r.returncode == 0, r.stdout + r.stderr
        time.sleep(1.1)                           # distinct second stamps
    pre = sorted(p.name for p in (hub / "backups").glob("health-hub-predeploy-*.sqlite3.gz"))
    daily = sorted(p.name for p in (hub / "backups").glob("health-hub-2*"))
    assert len(pre) == 3 and len(daily) == 7      # the 7 older daily snapshots are untouched


def test_failure_leaves_no_partial_files(tmp_path):
    hub = make_hub(tmp_path)
    (hub / "state" / "health-hub.sqlite3").write_bytes(b"not a database" * 100)
    r = run(tmp_path)
    assert r.returncode == 1 and "BACKUP_FAILED" in r.stdout
    assert list((hub / "backups").iterdir()) == []

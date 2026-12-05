"""Nightly archive job (2026-11-22). Uses the real age binary when available."""
import io
import json
import os
import shutil
import subprocess
import tarfile
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from app.archive_job import main
from app.db import Database
from app.raw_archive import RawArchive

AGE = shutil.which("age") or "/opt/homebrew/bin/age"
KEYGEN = shutil.which("age-keygen") or "/opt/homebrew/bin/age-keygen"
pytestmark = pytest.mark.skipif(not Path(AGE).exists(), reason="age not installed")


@pytest.fixture
def setup(tmp_path: Path):
    hub = tmp_path / "hub"; (hub / "secrets").mkdir(parents=True); (hub / "backups").mkdir(); (hub / "state").mkdir()
    identity = hub / "secrets" / "id.txt"
    subprocess.run([KEYGEN, "-o", str(identity)], check=True, capture_output=True)
    recipient = hub / "recipient.txt"
    recipient.write_text(subprocess.run([KEYGEN, "-y", str(identity)], check=True, capture_output=True, text=True).stdout)
    db = Database(hub / "state" / "hub.sqlite3"); db.initialize()
    db.connection.execute("INSERT INTO activities(source_system, source_record_id, activity_type, start_time_utc, start_time_local,"
                          " duration_s, distance_m, average_hr_bpm) VALUES ('garmin_fit','1','road_biking','2026-11-19T00:00:00+00:00',"
                          "'2026-11-19 08:00:00',3600,30000,140)")
    db.connection.execute("INSERT INTO wellness_daily(date_local, metric_name, value, unit, source_system) VALUES ('2026-10-22','restingHR',51,'bpm','intervals_icu')")
    db.connection.commit()
    from app.reconcile import reconcile_new
    reconcile_new(db.connection)
    db.close()
    (hub / "backups" / "health-hub-20261122T000000Z.sqlite3").write_bytes((hub / "state" / "hub.sqlite3").read_bytes())
    raw = RawArchive(hub / "raw")
    raw.store_healthkit_batch(b'[{"x":1}]', request_id="r1", records=1)
    raw.store_garmin_fit(b"FIT", start_local="2026-11-19 08:00:00", type_key="road_biking", distance_m=30000, activity_id="1")
    dropbox = tmp_path / "dropbox-archive"; dropbox.mkdir()
    args = ["--db", str(hub / "state" / "hub.sqlite3"), "--raw-root", str(hub / "raw"), "--backups", str(hub / "backups"),
            "--dropbox-archive", str(dropbox), "--recipient-file", str(recipient), "--identity", str(identity),
            "--export-state", str(hub / "state" / "export.json"), "--age", AGE, "--status-file", str(hub / "state" / "status.json")]
    return hub, dropbox, identity, args


def decrypt(identity, path):
    return subprocess.run([AGE, "-d", "-i", str(identity), str(path)], check=True, capture_output=True).stdout


def test_first_run_exports_everything_encrypted_and_verifiable(setup):
    hub, dropbox, identity, args = setup
    assert main(args) == 0
    status = json.loads((hub / "state" / "status.json").read_text())
    assert status["ok"] and status["dropbox_available"] and status["raw_export"]["new_objects"] == 2
    raw_files = list((dropbox / "backups-encrypted" / "raw").glob("hub-raw-*.tar.age"))
    assert len(raw_files) == 1
    with tarfile.open(fileobj=io.BytesIO(decrypt(identity, raw_files[0]))) as tar:
        names = sorted(tar.getnames())
    assert names == ["garmin-fit/2026/2026-11-19_080000_road_biking_30km_1.fit",
                     f"healthkit-raw/{names[1].split('/')[1]}/{names[1].split('/')[2]}"]
    db_files = list((dropbox / "backups-encrypted" / "db").glob("*.age"))
    assert len(db_files) == 1
    assert decrypt(identity, db_files[0]) == (hub / "backups" / "health-hub-20261122T000000Z.sqlite3").read_bytes()
    csv_text = (dropbox / "normalized" / "hub" / "activities" / "canonical-sessions.csv").read_text()
    assert csv_text.splitlines()[0].startswith("date_local,activity_type") and "2026-11-19,road_biking" in csv_text
    assert (dropbox / "normalized" / "hub" / "wellness" / "wellness-daily.csv").exists()
    manifests = list((dropbox / "manifests").glob("hub-export-*.json"))
    assert len(manifests) == 1 and json.loads(manifests[0].read_text())["age_recipient"].startswith("age1")
    assert list((hub / "raw" / "manifests").glob("raw-manifest-*.json"))
    # nothing unencrypted from the raw layer reaches Dropbox
    plain = [p for p in dropbox.rglob("*") if p.is_file() and p.suffix in {".fit", ".gz"}]
    assert plain == []


def test_second_run_is_incremental_and_db_export_is_weekly(setup):
    hub, dropbox, identity, args = setup
    assert main(args) == 0
    assert main(args) == 0
    status = json.loads((hub / "state" / "status.json").read_text())
    assert status["raw_export"] == {"new_objects": 0} and status["db_export"] == {"skipped": "not_due"}
    assert status["normalized_changed"] == 0
    RawArchive(hub / "raw").store_healthkit_batch(b'[{"x":2}]', request_id="r2", records=1)
    assert main(args) == 0
    assert json.loads((hub / "state" / "status.json").read_text())["raw_export"]["new_objects"] == 1


def test_db_export_keeps_newest_fourteen(setup):
    hub, dropbox, identity, args = setup
    target = dropbox / "backups-encrypted" / "db"; target.mkdir(parents=True)
    old = datetime.now(timezone.utc) - timedelta(days=30)
    for i in range(15):
        p = target / f"health-hub-202610{i:02d}.sqlite3.age"; p.write_bytes(b"old")
        os.utime(p, (old.timestamp() + i, old.timestamp() + i))
    assert main(args) == 0
    remaining = sorted(p.name for p in target.glob("*.age"))
    assert len(remaining) == 14 and remaining[-1].startswith("health-hub-2026")
    assert "health-hub-20261000.sqlite3.age" not in remaining


def test_dropbox_unavailable_is_reported_not_failed(setup):
    hub, dropbox, identity, args = setup
    shutil.rmtree(dropbox)
    assert main(args) == 0
    status = json.loads((hub / "state" / "status.json").read_text())
    assert status["ok"] and status["dropbox_available"] is False
    assert list((hub / "raw" / "manifests").glob("raw-manifest-*.json"))


def test_bad_recipient_fails_and_leaves_no_partial_file(setup):
    hub, dropbox, identity, args = setup
    bad = hub / "bad-recipient.txt"; bad.write_text("not-a-recipient")
    i = args.index("--recipient-file"); args[i + 1] = str(bad)
    assert main(args) == 1
    status = json.loads((hub / "state" / "status.json").read_text())
    assert status["ok"] is False
    assert not list((dropbox / "backups-encrypted").rglob("*.age")) if (dropbox / "backups-encrypted").exists() else True
    assert not list(dropbox.rglob(".*.tmp"))


def test_gzip_snapshot_is_exported_daily_as_is_and_restores_losslessly(setup):
    import gzip
    hub, dropbox, identity, args = setup
    plain = hub / "backups" / "health-hub-20261122T000000Z.sqlite3"
    packed = hub / "backups" / "health-hub-20261123T000000Z.sqlite3.gz"
    packed.write_bytes(gzip.compress(plain.read_bytes(), compresslevel=1))
    target = dropbox / "backups-encrypted" / "db"; target.mkdir(parents=True)
    week_old = datetime.now(timezone.utc) - timedelta(days=1)
    legacy = target / "health-hub-20261122.sqlite3.age"; legacy.write_bytes(b"old")
    os.utime(legacy, (week_old.timestamp(), week_old.timestamp()))
    assert main(args) == 0
    status = json.loads((hub / "state" / "status.json").read_text())
    assert status["db_export"]["source"] == packed.name
    new = [p for p in target.glob("*.gz.age")]
    assert len(new) == 1 and legacy.exists()
    assert gzip.decompress(decrypt(identity, new[0])) == plain.read_bytes()
    # a second run the same day is not due
    assert main(args) == 0
    assert json.loads((hub / "state" / "status.json").read_text())["db_export"] == {"skipped": "not_due"}

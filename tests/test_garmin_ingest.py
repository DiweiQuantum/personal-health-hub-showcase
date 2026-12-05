"""Hub Garmin FIT ingest (2026-11-22)."""
import hashlib
import json
import sqlite3
from pathlib import Path

import pytest

from app.db import Database
from app.garmin_ingest import ingest, main


def fake_decoder(path: Path):
    if b"BROKEN" in path.read_bytes():
        raise ValueError("bad fit")
    return {
        "sport": "cycling",
        "start_time_utc": "2026-11-19T00:00:00+00:00",
        "duration_s": 3600.0, "distance_m": 30000.0, "elevation_gain_m": 200.0,
        "average_power_w": 180.0, "normalized_power_w": 200.0,
        "average_hr_bpm": 140.0, "max_hr_bpm": 170.0, "average_cadence_rpm": 85.0,
        "streams": {"timestamp": ["t0", "t1"], "power": [180, 181], "heart_rate": [140, 141], "cadence": []},
        "decoder_errors": 0,
    }


@pytest.fixture
def setup(tmp_path: Path):
    db_path = tmp_path / "hub.sqlite3"
    db = Database(db_path)
    db.initialize()
    db.close()
    root = tmp_path / "garmin"
    (root / "raw" / "2026" / "11").mkdir(parents=True)
    (root / "indexes").mkdir()
    return db_path, root


def add_fit(root: Path, name: str, content: bytes, *, activity_id: str | None = None,
            activity_type: str = "road_biking"):
    rel = f"raw/2026/11/{name}.fit"
    (root / rel).write_bytes(content)
    index_path = root / "indexes" / "master_index.json"
    index = json.loads(index_path.read_text()) if index_path.exists() else {"activities": []}
    if activity_id:
        index["activities"].append({"activity_id": activity_id, "activity_type": activity_type,
                                    "start_time_local": "2026-11-19 08:00:00", "files": {"fit": rel}})
    index_path.write_text(json.dumps(index))
    return hashlib.sha256(content).hexdigest()


def rows(db_path: Path):
    con = sqlite3.connect(db_path)
    con.row_factory = sqlite3.Row
    try:
        acts = [dict(r) for r in con.execute("SELECT * FROM activities ORDER BY id")]
        streams = con.execute("SELECT activity_id, stream_name FROM activity_streams ORDER BY 1, 2").fetchall()
        return acts, streams
    finally:
        con.close()


def test_imports_new_fit_with_garmin_id_type_and_streams(setup):
    db_path, root = setup
    digest = add_fit(root, "ride", b"FIT-A", activity_id="25125975618")
    result = ingest(db_path, root, decoder=fake_decoder)
    assert result == {"files_seen": 1, "imported": 1, "already_present": 0, "decode_failed": 0,
                      "not_in_index": 0, "dry_run": 0, "reconcile_examined": 1, "reconcile_joined": 0,
                      "reconcile_singletons": 1, "reconcile_ambiguous": 0, "analytics_sessions": 1, "routes": 0}
    acts, streams = rows(db_path)
    assert len(acts) == 1
    a = acts[0]
    assert (a["source_system"], a["source_record_id"], a["source_revision"]) == ("garmin_fit", "25125975618", digest)
    assert a["activity_type"] == "road_biking"
    assert a["start_time_local"] == "2026-11-19 08:00:00"
    assert (a["acquisition_source"], a["source_device"]) == ("garmin_connect_sync", "garmin")
    # empty cadence stream is not stored; a file without positions adds no location stream
    assert [s[1] for s in streams] == ["heart_rate", "power", "timestamp"]


def test_rerun_is_idempotent(setup):
    db_path, root = setup
    add_fit(root, "ride", b"FIT-A", activity_id="1")
    ingest(db_path, root, decoder=fake_decoder)
    second = ingest(db_path, root, decoder=fake_decoder)
    assert (second["imported"], second["already_present"]) == (0, 1)
    assert len(rows(db_path)[0]) == 1


def test_renamed_file_with_known_hash_is_skipped(setup):
    """Existing hub rows were imported under older file names; hash is the identity."""
    db_path, root = setup
    digest = hashlib.sha256(b"FIT-OLD").hexdigest()
    con = sqlite3.connect(db_path)
    con.execute("INSERT INTO activities(source_system, source_record_id, source_revision, activity_type, start_time_utc)"
                " VALUES ('garmin_fit', 'old-name-stem', ?, 'cycling', '2026-10-01T00:00:00+00:00')", (digest,))
    con.commit(); con.close()
    add_fit(root, "renamed-later", b"FIT-OLD", activity_id="999")
    result = ingest(db_path, root, decoder=fake_decoder)
    assert (result["imported"], result["already_present"]) == (0, 1)
    assert len(rows(db_path)[0]) == 1


def test_hash_known_from_file_fingerprints_is_skipped(setup):
    db_path, root = setup
    digest = hashlib.sha256(b"FIT-FP").hexdigest()
    con = sqlite3.connect(db_path)
    con.execute("PRAGMA foreign_keys=OFF")
    cols = [r[1] for r in con.execute("PRAGMA table_info(activity_file_fingerprints)")]
    values = {"activity_id": 1, "source_payload_id": None, "raw_sha256": digest,
              "content_sha256": digest, "format": "fit"}
    con.execute(f"INSERT INTO activity_file_fingerprints({','.join(cols)}) VALUES ({','.join('?' * len(cols))})",
                [values.get(c) for c in cols])
    con.commit(); con.close()
    add_fit(root, "x", b"FIT-FP", activity_id="5")
    assert ingest(db_path, root, decoder=fake_decoder)["already_present"] == 1


def test_decode_failure_is_counted_and_nothing_written(setup):
    db_path, root = setup
    add_fit(root, "bad", b"BROKEN", activity_id="2")
    add_fit(root, "good", b"FIT-B", activity_id="3")
    result = ingest(db_path, root, decoder=fake_decoder)
    assert (result["imported"], result["decode_failed"]) == (1, 1)
    acts, _ = rows(db_path)
    assert [a["source_record_id"] for a in acts] == ["3"]


def test_file_missing_from_index_falls_back_to_stem_and_sport(setup):
    db_path, root = setup
    add_fit(root, "orphan", b"FIT-C")
    result = ingest(db_path, root, decoder=fake_decoder)
    assert result["not_in_index"] == 1
    a = rows(db_path)[0][0]
    assert (a["source_record_id"], a["activity_type"]) == ("orphan", "cycling")


def test_dry_run_writes_nothing(setup):
    db_path, root = setup
    add_fit(root, "ride", b"FIT-A", activity_id="1")
    assert ingest(db_path, root, dry_run=True, decoder=fake_decoder)["imported"] == 1
    assert rows(db_path)[0] == []


def test_refuses_unsupported_schema(setup):
    db_path, root = setup
    con = sqlite3.connect(db_path)
    con.execute("INSERT INTO schema_migrations(version) VALUES (5)")
    con.commit(); con.close()
    with pytest.raises(RuntimeError, match="unsupported_schema_version"):
        ingest(db_path, root, decoder=fake_decoder)


def test_does_not_create_startup_backups(setup):
    db_path, root = setup
    add_fit(root, "ride", b"FIT-A", activity_id="1")
    ingest(db_path, root, decoder=fake_decoder)
    assert list(db_path.parent.glob("*.backup-*")) == []


def test_missing_database_is_an_error_not_created(tmp_path: Path, capsys):
    assert main(["--db", str(tmp_path / "nope.sqlite3"), "--garmin-root", str(tmp_path)]) == 1
    assert not (tmp_path / "nope.sqlite3").exists()
    assert "hub_database_missing" in capsys.readouterr().out


def test_ingest_reconciles_new_activity_into_canonical_group(setup):
    db_path, root = setup
    add_fit(root, "ride", b"FIT-A", activity_id="1")
    ingest(db_path, root, decoder=fake_decoder)
    con = sqlite3.connect(db_path)
    try:
        assert con.execute("SELECT COUNT(*) FROM canonical_activity_members").fetchone()[0] == 1
    finally:
        con.close()
    assert ingest(db_path, root, decoder=fake_decoder)["reconcile_examined"] == 0

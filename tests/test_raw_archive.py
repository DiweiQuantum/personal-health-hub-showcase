"""L0 raw archive (2026-11-22): append-only, content-addressed, wired into both ingest paths."""
import base64
import gzip
import hashlib
import json
import sqlite3
import uuid
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app.db import Database
from app.garmin_ingest import ingest
from app.healthkit import create_healthkit_app
from app.raw_archive import RawArchive, RawArchiveConflict, garmin_fit_relative

TOKEN = "test-token"


def ledger_lines(root: Path):
    return [json.loads(line) for f in sorted((root / "ledger").glob("*.jsonl")) for line in f.read_text().splitlines()]


def test_store_is_idempotent_atomic_private_and_never_overwrites(tmp_path):
    archive = RawArchive(tmp_path / "raw")
    path, created = archive.store("x/a.json", b"hello", kind="t", compress=True)
    assert created and gzip.decompress(path.read_bytes()) == b"hello"
    assert oct(path.stat().st_mode & 0o777) == "0o600"
    assert oct(path.parent.stat().st_mode & 0o777) == "0o700"
    assert archive.store("x/a.json", b"hello", kind="t", compress=True) == (path, False)
    with pytest.raises(RawArchiveConflict):
        archive.store("x/a.json", b"different", kind="t", compress=True)
    assert gzip.decompress(path.read_bytes()) == b"hello"
    lines = ledger_lines(tmp_path / "raw")
    assert len(lines) == 1 and lines[0]["sha256"] == hashlib.sha256(b"hello").hexdigest() and lines[0]["bytes"] == 5
    assert not list((tmp_path / "raw" / "x").glob(".*"))  # no temp files left behind


def test_gzip_is_deterministic(tmp_path):
    a = RawArchive(tmp_path / "a").store("p.json", b"same bytes", kind="t", compress=True)[0].read_bytes()
    b = RawArchive(tmp_path / "b").store("p.json", b"same bytes", kind="t", compress=True)[0].read_bytes()
    assert a == b


@pytest.mark.parametrize("start,type_key,distance,activity,expected", [
    ("2026-04-18 06:54:57", "road_biking", 23700.0, "22564578772",
     "garmin-fit/2026/2026-04-18_065457_road_biking_23.7km_22564578772.fit"),        # convention sample
    ("2026-11-19 07:29:33", "road_biking", 7000.0, "1", "garmin-fit/2026/2026-11-19_072933_road_biking_7km_1.fit"),
    (None, "Road Biking!", None, "id/新界", "garmin-fit/unknown/unknown-date_000000_roadbiking_0km_id.fit"),
])
def test_garmin_fit_names_follow_convention_and_never_carry_place_names(start, type_key, distance, activity, expected):
    name = garmin_fit_relative(start, type_key, distance, activity)
    assert name == expected
    assert all(ord(c) < 128 for c in name)


# --- HealthKit raw batches -----------------------------------------------------------

def record(i):
    sid = str(uuid.UUID(int=i + 1))
    return {"schemaVersion": 1, "id": sid, "typeID": "HKQuantityTypeIdentifierBloodGlucose", "kind": "quantity",
            "part": 0, "recordVersion": 1, "snapshotHash": hashlib.sha256(sid.encode()).hexdigest(), "snapshotParts": 1,
            "start": 1700000000.0 + i, "end": 1700000000.0 + i, "value": 100.0, "canonicalUnit": "mg/dL",
            "metadata": {}, "attributes": {}, "points": [], "deleted": False, "privateLocation": False}


def post(client, raw, request_id):
    envelope = {"schema_version": 1, "request_id": request_id, "payload_sha256": hashlib.sha256(raw).hexdigest(),
                "payload_base64": base64.b64encode(raw).decode()}
    return client.post("/api/v1/healthkit/raw-batches", json=envelope,
                       headers={"X-HealthKit-Token": TOKEN, "X-Request-ID": request_id})


def test_accepted_batch_is_archived_byte_for_byte_and_replay_adds_nothing(tmp_path, monkeypatch):
    root = tmp_path / "raw"
    monkeypatch.setenv("PERSONAL_HEALTH_HUB_RAW_ARCHIVE_DIR", str(root))
    client = TestClient(create_healthkit_app(tmp_path / "db.sqlite3", expected_token=TOKEN))
    raw = json.dumps([record(i) for i in range(3)], separators=(",", ":")).encode()
    rid = str(uuid.uuid4())
    assert post(client, raw, rid).status_code == 200
    digest = hashlib.sha256(raw).hexdigest()
    blob = root / "healthkit-raw" / digest[:2] / f"{digest}.json.gz"
    assert gzip.decompress(blob.read_bytes()) == raw
    assert post(client, raw, rid).status_code == 200          # replay
    lines = ledger_lines(root)
    assert len(lines) == 1 and lines[0]["request_id"] == rid and lines[0]["records"] == 3


def test_archive_failure_returns_503_and_writes_no_rows(tmp_path, monkeypatch):
    blocker = tmp_path / "not-a-directory"
    blocker.write_text("x")
    monkeypatch.setenv("PERSONAL_HEALTH_HUB_RAW_ARCHIVE_DIR", str(blocker))
    db = tmp_path / "db.sqlite3"
    client = TestClient(create_healthkit_app(db, expected_token=TOKEN))
    raw = json.dumps([record(1)], separators=(",", ":")).encode()
    response = post(client, raw, str(uuid.uuid4()))
    assert response.status_code == 503
    con = sqlite3.connect(db)
    try:
        assert con.execute("SELECT COUNT(*) FROM healthkit_raw_samples").fetchone()[0] == 0
        assert con.execute("SELECT COUNT(*) FROM healthkit_raw_batches").fetchone()[0] == 0
    finally:
        con.close()


def test_no_archive_configured_keeps_previous_behaviour(tmp_path, monkeypatch):
    monkeypatch.delenv("PERSONAL_HEALTH_HUB_RAW_ARCHIVE_DIR", raising=False)
    client = TestClient(create_healthkit_app(tmp_path / "db.sqlite3", expected_token=TOKEN))
    raw = json.dumps([record(1)], separators=(",", ":")).encode()
    assert post(client, raw, str(uuid.uuid4())).status_code == 200


# --- Garmin FIT ----------------------------------------------------------------------

def test_garmin_ingest_archives_fit_with_convention_names(tmp_path):
    db = Database(tmp_path / "hub.sqlite3"); db.initialize(); db.close()
    garmin = tmp_path / "garmin"; (garmin / "raw" / "2026" / "11").mkdir(parents=True); (garmin / "indexes").mkdir()
    rel = "raw/2026/11/2026-11-19_0729_新界-公路骑行_18.0km_25125975618.fit"
    (garmin / rel).write_bytes(b"FIT-BYTES")
    (garmin / "indexes" / "master_index.json").write_text(json.dumps({"activities": [{
        "activity_id": "25125975618", "activity_type": "road_biking", "start_time_local": "2026-11-19 07:29:33",
        "summary": {"distance_km": 18.0}, "files": {"fit": rel}}]}))
    decoder = lambda p: {"start_time_utc": "2026-11-18T23:29:33+00:00", "duration_s": 3600.0, "streams": {}}
    archive = RawArchive(tmp_path / "raw")
    first = ingest(tmp_path / "hub.sqlite3", garmin, decoder=decoder, raw_archive=archive)
    assert first["raw_archived"] == 1
    stored = tmp_path / "raw" / "garmin-fit" / "2026" / "2026-11-19_072933_road_biking_18km_25125975618.fit"
    assert stored.read_bytes() == b"FIT-BYTES"
    assert ingest(tmp_path / "hub.sqlite3", garmin, decoder=decoder, raw_archive=archive)["raw_archived"] == 0


def test_fit_missing_from_index_is_named_by_content_hash(tmp_path):
    db = Database(tmp_path / "hub.sqlite3"); db.initialize(); db.close()
    garmin = tmp_path / "garmin"; (garmin / "raw" / "2026").mkdir(parents=True); (garmin / "indexes").mkdir()
    (garmin / "raw" / "2026" / "2026-11-19_新界-公路骑行_18.0km_1.fit").write_bytes(b"ORPHAN")
    decoder = lambda p: {"start_time_utc": "2026-11-18T23:29:33+00:00", "duration_s": 60.0, "streams": {}}
    ingest(tmp_path / "hub.sqlite3", garmin, decoder=decoder, raw_archive=RawArchive(tmp_path / "raw"))
    names = [p.name for p in (tmp_path / "raw" / "garmin-fit").rglob("*.fit")]
    assert names == [f"unknown-date_000000_unknown_0km_sha{hashlib.sha256(b'ORPHAN').hexdigest()[:16]}.fit"]

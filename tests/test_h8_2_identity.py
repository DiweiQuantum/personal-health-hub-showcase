import base64
import hashlib
import json
from pathlib import Path
from uuid import UUID

import pytest
from fastapi.testclient import TestClient

from app.healthkit import create_healthkit_app

TOKEN = "test-token"
TYPE = "HKQuantityTypeIdentifierBloodGlucose"
SAMPLE_UUID = "AABBCCDD-0011-2233-4455-66778899AABB"
SNAPSHOT_V1 = "a" * 64
SNAPSHOT_V2 = "b" * 64


def record(sample_id: str, *, snapshot: str = SNAPSHOT_V1, part: int = 0, value: float = 95.0):
    return {
        "schemaVersion": 1,
        "id": sample_id,
        "typeID": TYPE,
        "kind": "quantity",
        "part": part,
        "recordVersion": 1,
        "snapshotHash": snapshot,
        "snapshotParts": 1,
        "start": 1700000000.0,
        "end": 1700000001.0,
        "value": value,
        "canonicalUnit": "mg/dL",
        "metadata": {},
        "attributes": {},
        "points": [],
        "deleted": False,
        "privateLocation": False,
    }


def post_raw(client: TestClient, records, request_id: str):
    raw = json.dumps(records, separators=(",", ":")).encode()
    envelope = {
        "schema_version": 1,
        "request_id": request_id,
        "payload_sha256": hashlib.sha256(raw).hexdigest(),
        "payload_base64": base64.b64encode(raw).decode(),
    }
    response = client.post(
        "/api/v1/healthkit/raw-batches",
        headers={"X-HealthKit-Token": TOKEN, "X-Request-ID": str(UUID(request_id))},
        json=envelope,
    )
    return response, raw, envelope


def client(tmp_path: Path) -> TestClient:
    return TestClient(create_healthkit_app(tmp_path / "synthetic.sqlite3", expected_token=TOKEN))


def test_uuid_case_variants_share_identity_and_preserve_wire_ack_contract(tmp_path: Path):
    c = client(tmp_path)
    upper = record(SAMPLE_UUID)
    first, raw, envelope = post_raw(c, [upper], "AABBCCDD-1111-2222-3333-444455556666")
    assert first.status_code == 200
    assert first.json() == {
        "request_id": str(UUID(envelope["request_id"])),
        "payload_sha256": hashlib.sha256(raw).hexdigest(),
        "received": 1,
        "committed": True,
    }

    lower = record(SAMPLE_UUID.lower())
    second, _, _ = post_raw(c, [lower], "aabbccdd-7777-8888-9999-aaaabbbbcccc")
    assert second.status_code == 200
    assert second.json()["committed"] is True
    rows = c.app.state.healthkit_store.connection.execute(
        "SELECT uuid, COUNT(*) AS count FROM healthkit_raw_samples GROUP BY type, uuid"
    ).fetchall()
    assert [(row["uuid"], row["count"]) for row in rows] == [(str(UUID(SAMPLE_UUID)), 1)]


def test_snapshot_versions_and_parts_keep_existing_rules(tmp_path: Path):
    c = client(tmp_path)
    first, _, _ = post_raw(c, [record(SAMPLE_UUID, snapshot=SNAPSHOT_V1)], "11111111-1111-1111-1111-111111111111")
    assert first.status_code == 200

    second, _, _ = post_raw(c, [record(SAMPLE_UUID.lower(), snapshot=SNAPSHOT_V2)], "22222222-2222-2222-2222-222222222222")
    assert second.status_code == 200
    conflict, _, _ = post_raw(
        c,
        [record(SAMPLE_UUID, snapshot=SNAPSHOT_V1, value=96.0)],
        "33333333-3333-3333-3333-333333333333",
    )
    assert conflict.status_code == 409
    assert conflict.json() == {"detail": "snapshot_part_conflict"}
    count = c.app.state.healthkit_store.connection.execute(
        "SELECT COUNT(*) FROM healthkit_raw_samples"
    ).fetchone()[0]
    assert count == 2


def test_tombstone_uses_same_uuid_normalization_semantics(tmp_path: Path):
    c = client(tmp_path)
    inserted, _, _ = post_raw(c, [record(SAMPLE_UUID)], "44444444-4444-4444-4444-444444444444")
    assert inserted.status_code == 200
    tombstone = record(SAMPLE_UUID.lower(), part=-1, snapshot=SNAPSHOT_V1)
    tombstone.update({"deleted": True, "start": None, "end": None, "value": None, "canonicalUnit": None})
    deleted, _, _ = post_raw(c, [tombstone], "55555555-5555-5555-5555-555555555555")
    assert deleted.status_code == 200
    replay, _, _ = post_raw(c, [record(SAMPLE_UUID)], "66666666-6666-6666-6666-666666666666")
    assert replay.status_code == 200
    connection = c.app.state.healthkit_store.connection
    assert connection.execute("SELECT uuid FROM healthkit_raw_tombstones").fetchone()[0] == str(UUID(SAMPLE_UUID))
    assert connection.execute("SELECT COUNT(*) FROM healthkit_raw_complete_snapshots").fetchone()[0] == 0


def test_preexisting_case_collision_is_rejected_not_merged(tmp_path: Path):
    path = tmp_path / "synthetic.sqlite3"
    first = create_healthkit_app(path, expected_token=TOKEN)
    connection = first.state.healthkit_store.connection
    connection.executemany(
        "INSERT INTO healthkit_raw_samples(type, uuid, part, hash, snapshot, expected, body_json) VALUES (?, ?, ?, ?, ?, ?, ?)",
        [
            (TYPE, SAMPLE_UUID, 0, "1" * 64, SNAPSHOT_V1, 1, "{}"),
            (TYPE, SAMPLE_UUID.lower(), 0, "2" * 64, SNAPSHOT_V1, 1, "{}"),
        ],
    )
    connection.commit()
    connection.close()
    with pytest.raises(ValueError, match="raw_identity_conflict"):
        create_healthkit_app(path, expected_token=TOKEN)


def test_activity_summary_ids_remain_case_sensitive(tmp_path: Path):
    c = client(tmp_path)
    summary = record("activity-summary:2026-10-29")
    summary.update({"typeID": "HKActivitySummaryTypeIdentifier", "kind": "activitySummary", "value": None, "canonicalUnit": None})
    first, _, _ = post_raw(c, [summary], "77777777-7777-7777-7777-777777777777")
    assert first.status_code == 200
    other = dict(summary)
    other["id"] = "activity-summary:2026-10-29".upper()
    second, _, _ = post_raw(c, [other], "88888888-8888-8888-8888-888888888888")
    assert second.status_code == 422

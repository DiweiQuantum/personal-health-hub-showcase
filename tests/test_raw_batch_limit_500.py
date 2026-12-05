"""Raw batch record-count limit raised from 64 to 500 (2026-11-22 hub).

The raw payload byte limit (1,000,000) and the request-body limit are unchanged,
so a 64-record client keeps working and the server accepts the larger batches
first; the client is switched afterwards.
"""
import base64
import hashlib
import json
import sqlite3
import uuid
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app.healthkit import create_healthkit_app
from app.healthkit.raw import MAX_RAW_BATCH_RECORDS

TOKEN = "test-token"
TYPE = "HKQuantityTypeIdentifierBloodGlucose"


def record(index: int, *, points: int = 0):
    sample_id = str(uuid.UUID(int=0xA0000000_0000_4000_8000_000000000000 + index))
    return {
        "schemaVersion": 1,
        "id": sample_id,
        "typeID": TYPE,
        "kind": "quantity",
        "part": 0,
        "recordVersion": 1,
        "snapshotHash": hashlib.sha256(sample_id.encode()).hexdigest(),
        "snapshotParts": 1,
        "start": 1700000000.0 + index * 300,
        "end": 1700000000.0 + index * 300,
        "value": 100.0,
        "canonicalUnit": "mg/dL",
        "source": {"name": "Synthetic", "bundle": "test.synthetic", "osVersion": "27.0"},
        "metadata": {},
        "attributes": {},
        "points": [{"time": 1700000000.0 + i, "value": 100.0} for i in range(points)],
        "deleted": False,
        "privateLocation": False,
    }


def post(client: TestClient, records):
    raw = json.dumps(records, separators=(",", ":")).encode()
    request_id = str(uuid.uuid4())
    envelope = {
        "schema_version": 1,
        "request_id": request_id,
        "payload_sha256": hashlib.sha256(raw).hexdigest(),
        "payload_base64": base64.b64encode(raw).decode(),
    }
    response = client.post(
        "/api/v1/healthkit/raw-batches",
        headers={"X-HealthKit-Token": TOKEN, "X-Request-ID": request_id},
        json=envelope,
    )
    return response, raw, request_id


def counts(db: Path):
    con = sqlite3.connect(db)
    try:
        return (
            con.execute("SELECT COUNT(*) FROM healthkit_raw_samples").fetchone()[0],
            con.execute("SELECT COUNT(*) FROM healthkit_raw_batches").fetchone()[0],
        )
    finally:
        con.close()


@pytest.fixture
def env(tmp_path: Path):
    db = tmp_path / "synthetic.sqlite3"
    return TestClient(create_healthkit_app(db, expected_token=TOKEN)), db


def test_limit_constant_is_500():
    assert MAX_RAW_BATCH_RECORDS == 500


@pytest.mark.parametrize("size", [1, 64, 65, 500])
def test_accepts_batches_up_to_500(env, size):
    client, db = env
    response, raw, request_id = post(client, [record(i) for i in range(size)])
    assert response.status_code == 200
    assert response.json() == {
        "request_id": request_id,
        "payload_sha256": hashlib.sha256(raw).hexdigest(),
        "received": size,
        "committed": True,
    }
    assert counts(db) == (size, 1)


def test_500_record_batch_is_well_under_byte_limit(env):
    client, _ = env
    _, raw, _ = post(client, [record(i) for i in range(500)])
    assert len(raw) < 1_000_000


def test_rejects_501_without_writes(env):
    client, db = env
    response, _, _ = post(client, [record(i) for i in range(501)])
    assert response.status_code == 422
    assert counts(db) == (0, 0)


def test_rejects_empty_batch(env):
    client, db = env
    response, _, _ = post(client, [])
    assert response.status_code == 422
    assert counts(db) == (0, 0)


def test_byte_limit_still_applies_below_record_limit(env):
    client, db = env
    # 200 records with 256 points each is far over 1 MB raw.
    response, raw, _ = post(client, [record(i, points=256) for i in range(200)])
    assert len(raw) > 1_000_000
    assert response.status_code in (413, 422)
    assert counts(db) == (0, 0)


def test_replay_of_500_batch_returns_same_ack_without_new_rows(env):
    client, db = env
    records = [record(i) for i in range(500)]
    raw = json.dumps(records, separators=(",", ":")).encode()
    request_id = str(uuid.uuid4())
    envelope = {
        "schema_version": 1,
        "request_id": request_id,
        "payload_sha256": hashlib.sha256(raw).hexdigest(),
        "payload_base64": base64.b64encode(raw).decode(),
    }
    headers = {"X-HealthKit-Token": TOKEN, "X-Request-ID": request_id}
    first = client.post("/api/v1/healthkit/raw-batches", headers=headers, json=envelope)
    second = client.post("/api/v1/healthkit/raw-batches", headers=headers, json=envelope)
    assert first.status_code == second.status_code == 200
    assert first.json() == second.json()
    assert counts(db) == (500, 1)

    changed = json.dumps(records[:499], separators=(",", ":")).encode()
    conflict = client.post(
        "/api/v1/healthkit/raw-batches",
        headers=headers,
        json={**envelope, "payload_sha256": hashlib.sha256(changed).hexdigest(),
              "payload_base64": base64.b64encode(changed).decode()},
    )
    assert conflict.status_code == 409
    assert counts(db) == (500, 1)


def test_accepts_healthkit_heart_rate_motion_context_key(env):
    # iOS sends the full HKMetadataKeyHeartRateMotionContext string; it was rejected as unsafe_metadata.
    client, db = env
    row = record(0)
    row["metadata"] = {"HKMetadataKeyHeartRateMotionContext": "1"}
    response, _, _ = post(client, [row])
    assert response.status_code == 200
    assert counts(db) == (1, 1)


def test_unknown_metadata_key_is_still_rejected(env):
    client, db = env
    row = record(0)
    row["metadata"] = {"HKMetadataKeyExternalUUID": "x"}
    response, _, _ = post(client, [row])
    assert response.status_code == 422
    assert counts(db) == (0, 0)

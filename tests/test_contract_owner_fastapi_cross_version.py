import base64
import hashlib
import json
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app.healthkit import create_healthkit_app


TOKEN = "synthetic-origin-token"
REQUEST_ID = "00000000-0000-0000-0000-000000000a01"
UPPER_REQUEST_ID = REQUEST_ID.upper()


def _record() -> dict[str, object]:
    return {
        "schemaVersion": 1,
        "id": "00000000-0000-0000-0000-000000000202",
        "typeID": "HKQuantityTypeIdentifierRestingHeartRate",
        "kind": "quantity",
        "part": 0,
        "recordVersion": 1,
        "snapshotHash": "a" * 64,
        "snapshotParts": 1,
        "pointTimeBasis": "utcEpochSeconds",
        "start": 1_700_000_000.0,
        "end": 1_700_000_001.0,
        "value": 52.0,
        "canonicalUnit": "count/min",
        "metadata": {},
        "attributes": {},
        "points": [],
        "deleted": False,
        "privateLocation": False,
    }


def _client(tmp_path: Path) -> TestClient:
    return TestClient(create_healthkit_app(tmp_path / "synthetic.sqlite3", expected_token=TOKEN))


def _headers(request_id: str) -> dict[str, str]:
    return {
        "Content-Type": "application/json",
        "X-HealthKit-Token": TOKEN,
        "X-Request-ID": request_id,
    }


def _envelope(payload: bytes, request_id: str) -> bytes:
    return json.dumps(
        {
            "schema_version": 1,
            "request_id": request_id,
            "payload_sha256": hashlib.sha256(payload).hexdigest(),
            "payload_base64": base64.b64encode(payload).decode("ascii"),
        },
        separators=(",", ":"),
    ).encode("utf-8")


def _payload() -> bytes:
    return json.dumps([_record()], separators=(",", ":")).encode("utf-8")


def _counts(client: TestClient) -> tuple[int, int]:
    connection = client.app.state.healthkit_store.connection
    return (
        connection.execute("SELECT COUNT(*) FROM healthkit_raw_batches").fetchone()[0],
        connection.execute("SELECT COUNT(*) FROM healthkit_raw_samples").fetchone()[0],
    )


def test_swift_uppercase_replay_returns_canonical_ack_without_duplicate_writes(tmp_path: Path):
    payload = _payload()
    client = _client(tmp_path)

    first = client.post(
        "/api/v1/healthkit/raw-batches",
        content=_envelope(payload, UPPER_REQUEST_ID),
        headers=_headers(UPPER_REQUEST_ID),
    )
    replay = client.post(
        "/api/v1/healthkit/raw-batches",
        content=_envelope(payload, REQUEST_ID),
        headers=_headers(REQUEST_ID),
    )

    expected_ack = {
        "request_id": REQUEST_ID,
        "payload_sha256": hashlib.sha256(payload).hexdigest(),
        "received": 1,
        "committed": True,
    }
    assert first.status_code == 200
    assert first.json() == expected_ack
    assert replay.status_code == 200
    assert replay.json() == expected_ack
    assert _counts(client) == (1, 1)


def test_escaped_equivalent_nested_duplicate_key_fails_before_any_sqlite_write(
    tmp_path: Path,
):
    encoded_record = json.dumps(_record(), separators=(",", ":"))
    duplicate_record = encoded_record.replace(
        '"metadata":{},',
        '"metadata":{"HKTimeZone":"UTC","\\u0048KTimeZone":"UTC"},',
        1,
    )
    duplicate_payload = ("[" + duplicate_record + "]").encode("utf-8")
    client = _client(tmp_path)

    response = client.post(
        "/api/v1/healthkit/raw-batches",
        content=_envelope(duplicate_payload, UPPER_REQUEST_ID),
        headers=_headers(UPPER_REQUEST_ID),
    )

    assert response.status_code == 422
    assert response.json() == {"detail": "invalid_raw_batch"}
    assert _counts(client) == (0, 0)


@pytest.mark.parametrize(
    "request_id",
    [
        "00000000000000000000000000000a01",
        "{00000000-0000-0000-0000-000000000a01}",
        "00000000-0000-0000-0000-000000000a0z",
    ],
)
def test_malformed_uuid_forms_fail_closed_without_any_sqlite_write(
    tmp_path: Path, request_id: str
):
    client = _client(tmp_path)
    payload = _payload()

    response = client.post(
        "/api/v1/healthkit/raw-batches",
        content=_envelope(payload, request_id),
        headers=_headers(request_id),
    )

    assert response.status_code == 422
    assert response.json() == {"detail": "invalid_raw_batch"}
    assert _counts(client) == (0, 0)

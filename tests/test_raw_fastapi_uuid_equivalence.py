import base64
import hashlib
import json
from pathlib import Path

from fastapi.testclient import TestClient

from app.healthkit import create_healthkit_app


TOKEN = "synthetic-origin-token"
REQUEST_ID = "00000000-0000-0000-0000-000000000a01"
UPPER_REQUEST_ID = REQUEST_ID.upper()
OTHER_REQUEST_ID = "00000000-0000-0000-0000-000000000a02"
INVALID_REQUEST_ID = "00000000000000000000000000000a01"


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


def _payload() -> bytes:
    return json.dumps([_record()], separators=(",", ":")).encode("utf-8")


def _envelope(payload: bytes, request_id: str) -> bytes:
    body = {
        "schema_version": 1,
        "request_id": request_id,
        "payload_sha256": hashlib.sha256(payload).hexdigest(),
        "payload_base64": base64.b64encode(payload).decode("ascii"),
    }
    return json.dumps(body, separators=(",", ":")).encode("utf-8")


def _counts(client: TestClient) -> tuple[int, int]:
    connection = client.app.state.healthkit_store.connection
    return (
        connection.execute("SELECT COUNT(*) FROM healthkit_raw_batches").fetchone()[0],
        connection.execute("SELECT COUNT(*) FROM healthkit_raw_samples").fetchone()[0],
    )


def test_raw_batch_accepts_swift_uppercase_uuid_in_header_and_envelope(tmp_path: Path):
    payload = _payload()
    client = _client(tmp_path)

    response = client.post(
        "/api/v1/healthkit/raw-batches",
        content=_envelope(payload, UPPER_REQUEST_ID),
        headers=_headers(UPPER_REQUEST_ID),
    )

    assert response.status_code == 200
    assert response.json() == {
        "request_id": REQUEST_ID,
        "payload_sha256": hashlib.sha256(payload).hexdigest(),
        "received": 1,
        "committed": True,
    }
    assert _counts(client) == (1, 1)


def test_raw_batch_accepts_lowercase_uuid_in_header_and_envelope(tmp_path: Path):
    payload = _payload()
    client = _client(tmp_path)

    response = client.post(
        "/api/v1/healthkit/raw-batches",
        content=_envelope(payload, REQUEST_ID),
        headers=_headers(REQUEST_ID),
    )

    assert response.status_code == 200
    assert response.json()["request_id"] == REQUEST_ID
    assert _counts(client) == (1, 1)


def test_raw_batch_rejects_uuid_mismatch_without_writes(tmp_path: Path):
    payload = _payload()
    client = _client(tmp_path)

    response = client.post(
        "/api/v1/healthkit/raw-batches",
        content=_envelope(payload, REQUEST_ID),
        headers=_headers(OTHER_REQUEST_ID),
    )

    assert response.status_code == 422
    assert response.json() == {"detail": "invalid_raw_batch"}
    assert _counts(client) == (0, 0)


def test_raw_batch_rejects_invalid_uuid_without_writes(tmp_path: Path):
    payload = _payload()
    invalid_request_id = INVALID_REQUEST_ID
    client = _client(tmp_path)

    response = client.post(
        "/api/v1/healthkit/raw-batches",
        content=_envelope(payload, invalid_request_id),
        headers=_headers(REQUEST_ID),
    )

    assert response.status_code == 422
    assert response.json() == {"detail": "invalid_raw_batch"}
    assert _counts(client) == (0, 0)


def test_raw_batch_replay_is_idempotent_across_uuid_casing(tmp_path: Path):
    payload = _payload()
    client = _client(tmp_path)
    body = _envelope(payload, UPPER_REQUEST_ID)

    first = client.post(
        "/api/v1/healthkit/raw-batches",
        content=body,
        headers=_headers(UPPER_REQUEST_ID),
    )
    replay = client.post(
        "/api/v1/healthkit/raw-batches",
        content=_envelope(payload, REQUEST_ID),
        headers=_headers(REQUEST_ID),
    )

    assert first.status_code == 200
    assert replay.status_code == 200
    assert replay.json() == first.json()
    assert _counts(client) == (1, 1)


def test_raw_batch_rejects_braced_uuid_header_without_writes(tmp_path: Path):
    payload = _payload()
    client = _client(tmp_path)

    response = client.post(
        "/api/v1/healthkit/raw-batches",
        content=_envelope(payload, REQUEST_ID),
        headers=_headers("{" + REQUEST_ID + "}"),
    )

    assert response.status_code == 422
    assert response.json() == {"detail": "invalid_raw_batch"}
    assert _counts(client) == (0, 0)


def test_raw_batch_rejects_invalid_payload_without_writes(tmp_path: Path):
    client = _client(tmp_path)
    invalid_payload = b"not-json"

    response = client.post(
        "/api/v1/healthkit/raw-batches",
        content=_envelope(invalid_payload, REQUEST_ID),
        headers=_headers(REQUEST_ID),
    )

    assert response.status_code == 422
    assert response.json() == {"detail": "invalid_raw_batch"}
    assert _counts(client) == (0, 0)


def test_raw_batch_rejects_duplicate_envelope_key_without_writes(tmp_path: Path):
    payload = _payload()
    digest = hashlib.sha256(payload).hexdigest()
    encoded = base64.b64encode(payload).decode("ascii")
    body = (
        '{"schema_version":1,'
        f'"request_id":"{REQUEST_ID}",'
        f'"request_id":"{REQUEST_ID}",'
        f'"payload_sha256":"{digest}",'
        f'"payload_base64":"{encoded}"}}'
    ).encode("utf-8")
    client = _client(tmp_path)

    response = client.post(
        "/api/v1/healthkit/raw-batches",
        content=body,
        headers=_headers(REQUEST_ID),
    )

    assert response.status_code == 422
    assert response.json() == {"detail": "invalid_raw_batch"}
    assert _counts(client) == (0, 0)


def test_raw_batch_rejects_duplicate_payload_key_without_writes(tmp_path: Path):
    encoded_record = json.dumps(_record(), separators=(",", ":"))
    duplicate_record = encoded_record.replace(
        '"metadata":{},', '"metadata":{},"metadata":{},', 1
    )
    payload = ("[" + duplicate_record + "]").encode("utf-8")
    client = _client(tmp_path)

    response = client.post(
        "/api/v1/healthkit/raw-batches",
        content=_envelope(payload, REQUEST_ID),
        headers=_headers(REQUEST_ID),
    )

    assert response.status_code == 422
    assert response.json() == {"detail": "invalid_raw_batch"}
    assert _counts(client) == (0, 0)

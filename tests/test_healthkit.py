import json
from pathlib import Path

from fastapi.testclient import TestClient

from app.healthkit import create_healthkit_app


SAMPLE = {
    "source_record_id": "hk-1",
    "source_revision": "1",
    "source_bundle_id": "com.apple.Health",
    "source_name": "Apple Watch",
    "device_id": "watch-test",
    "metric_type": "restingHeartRate",
    "start_time": "2026-10-21T22:00:00+08:00",
    "end_time": "2026-10-21T22:00:00+08:00",
    "timezone": "+08:00",
    "value": 52,
    "unit": "count/min",
    "metadata": {"aggregation": "sample"},
}


def client(tmp_path: Path) -> TestClient:
    return TestClient(create_healthkit_app(tmp_path / "healthkit.sqlite3", expected_token="test-token"))


def test_healthkit_requires_authentication(tmp_path: Path):
    response = client(tmp_path).get("/api/v1/healthkit/status")
    assert response.status_code == 401


def test_samples_are_idempotent_and_status_is_value_free(tmp_path: Path):
    c = client(tmp_path)
    headers = {"X-HealthKit-Token": "test-token"}
    first = c.post("/api/v1/healthkit/samples", json={"samples": [SAMPLE]}, headers=headers)
    second = c.post("/api/v1/healthkit/samples", json={"samples": [SAMPLE]}, headers=headers)
    assert first.json()["accepted"] == 1
    assert second.json()["duplicates"] == 1
    status = c.get("/api/v1/healthkit/status", headers=headers)
    assert status.json()["samples"] == 1
    # last_ingested_at is a wall-clock timestamp and may contain "52" by chance.
    value_free = {k: v for k, v in status.json().items() if k != "last_ingested_at"}
    assert "52" not in json.dumps(value_free)


def test_sleep_requires_stage_and_deletion_is_tombstoned(tmp_path: Path):
    c = client(tmp_path)
    headers = {"X-HealthKit-Token": "test-token"}
    bad = {**SAMPLE, "source_record_id": "sleep-1", "metric_type": "sleepAnalysis", "unit": "min"}
    assert c.post("/api/v1/healthkit/samples", json={"samples": [bad]}, headers=headers).status_code == 422
    c.post("/api/v1/healthkit/samples", json={"samples": [SAMPLE]}, headers=headers)
    deleted = c.post("/api/v1/healthkit/deletions", json={"source_record_ids": ["hk-1"]}, headers=headers)
    assert deleted.json() == {"deleted": 1, "duplicates": 0}
    assert c.get("/api/v1/healthkit/status", headers=headers).json()["deletions"] == 1


def test_deletion_before_sample_prevents_resurrection(tmp_path: Path):
    c = client(tmp_path)
    headers = {"X-HealthKit-Token": "test-token"}
    deleted = c.post(
        "/api/v1/healthkit/deletions",
        json={"source_record_ids": ["hk-late"]},
        headers=headers,
    )
    assert deleted.json() == {"deleted": 1, "duplicates": 0}
    late_sample = {**SAMPLE, "source_record_id": "hk-late"}
    response = c.post(
        "/api/v1/healthkit/samples",
        json={"samples": [late_sample]},
        headers=headers,
    )
    assert response.status_code == 409
    assert response.json() == {"detail": "sample_tombstoned"}
    assert c.get("/api/v1/healthkit/status", headers=headers).json()["samples"] == 0


def test_duplicate_deletion_is_idempotent(tmp_path: Path):
    c = client(tmp_path)
    headers = {"X-HealthKit-Token": "test-token"}
    payload = {"source_record_ids": ["hk-deleted"]}
    assert c.post("/api/v1/healthkit/deletions", json=payload, headers=headers).json() == {
        "deleted": 1,
        "duplicates": 0,
    }
    assert c.post("/api/v1/healthkit/deletions", json=payload, headers=headers).json() == {
        "deleted": 0,
        "duplicates": 1,
    }


def test_timezone_is_normalized_to_utc_but_offset_is_preserved(tmp_path: Path):
    c = client(tmp_path)
    headers = {"X-HealthKit-Token": "test-token"}
    response = c.post("/api/v1/healthkit/samples", json={"samples": [SAMPLE]}, headers=headers)
    assert response.status_code == 200
    row = c.app.state.healthkit_store.connection.execute(
        "SELECT start_time_utc, timezone FROM healthkit_samples WHERE source_record_id = ?",
        ("hk-1",),
    ).fetchone()
    assert row["start_time_utc"] == "2026-10-21T14:00:00+00:00"
    assert row["timezone"] == "+08:00"


def test_batch_limit_rejects_oversized_request(tmp_path: Path):
    c = client(tmp_path)
    headers = {"X-HealthKit-Token": "test-token"}
    response = c.post(
        "/api/v1/healthkit/samples",
        json={"samples": [SAMPLE] * 501},
        headers=headers,
    )
    assert response.status_code == 422


def test_metadata_limit_rejects_oversized_request(tmp_path: Path):
    c = client(tmp_path)
    headers = {"X-HealthKit-Token": "test-token"}
    oversized = {**SAMPLE, "metadata": {"payload": "x" * 17_000}}
    response = c.post(
        "/api/v1/healthkit/samples",
        json={"samples": [oversized]},
        headers=headers,
    )
    assert response.status_code == 422


def test_healthkit_is_mounted_on_existing_database_and_uses_migration(tmp_path: Path, monkeypatch):
    from app.main import create_app

    monkeypatch.setenv("HEALTHKIT_INGESTION_TOKEN", "integration-token")
    app = create_app(tmp_path / "existing.sqlite3")
    c = TestClient(app)
    headers = {"X-HealthKit-Token": "integration-token"}
    assert c.get("/health").json() == {"status": "ok", "database": "ok"}
    assert c.get("/api/v1/healthkit/status", headers=headers).json()["samples"] == 0
    migrations = app.state.database.connection.execute(
        "SELECT version FROM schema_migrations ORDER BY version"
    ).fetchall()
    assert [row[0] for row in migrations] == [1, 2, 3, 4]

    camel_sample = {
        **SAMPLE,
        "id": "hk-camel",
        "metricType": "restingHeartRate",
        "start": SAMPLE["start_time"],
        "end": SAMPLE["end_time"],
    }
    response = c.post("/api/v1/healthkit/samples", headers=headers, json={"samples": [camel_sample]})
    assert response.status_code == 200
    assert app.state.database.connection.execute("SELECT COUNT(*) FROM healthkit_samples").fetchone()[0] == 1


def test_healthkit_does_not_change_existing_activity_rows(tmp_path: Path, monkeypatch):
    from app.main import create_app
    from app.db import Database

    db_path = tmp_path / "existing.sqlite3"
    database = Database(db_path)
    database.initialize()
    database.connection.execute(
        "INSERT INTO activities(source_system, source_record_id, activity_type, start_time_utc) VALUES (?, ?, ?, ?)",
        ("intervals_icu", "activity-1", "cycling", "2026-10-21T00:00:00Z"),
    )
    database.connection.commit()
    database.close()
    monkeypatch.setenv("HEALTHKIT_INGESTION_TOKEN", "integration-token")
    app = create_app(db_path)
    c = TestClient(app)
    response = c.post(
        "/api/v1/healthkit/samples",
        headers={"X-HealthKit-Token": "integration-token"},
        json={"samples": [SAMPLE]},
    )
    assert response.status_code == 200
    assert app.state.database.connection.execute("SELECT COUNT(*) FROM activities").fetchone()[0] == 1

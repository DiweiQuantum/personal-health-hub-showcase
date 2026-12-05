from pathlib import Path
import json

from app.db import Database
from app.metrics import normalized_power, training_metrics
from app.sync import import_activity


def test_schema_has_required_tables(tmp_path: Path):
    db = Database(tmp_path / "hub.sqlite3")
    db.initialize()
    names = {row[0] for row in db.connection.execute("select name from sqlite_master where type='table'")}
    assert {"source_payloads", "sync_runs", "activities", "activity_streams", "wellness_daily", "fitness_daily", "athlete_settings_history", "calendar_events", "metric_definitions", "ai_reports"} <= names


def test_activity_import_is_idempotent(tmp_path: Path):
    db = Database(tmp_path / "hub.sqlite3")
    db.initialize()
    activity = {"source_record_id": "garmin-1", "activity_type": "cycling", "start_time_utc": "2026-10-01T00:00:00Z", "duration_s": 3600, "distance_m": 30000}
    first = import_activity(db, activity, ["timestamp", "power", "heart_rate"])
    second = import_activity(db, activity, ["timestamp", "power", "heart_rate"])
    assert first == second
    assert db.connection.execute("select count(*) from activities").fetchone()[0] == 1


def test_training_metrics_require_ftp_for_load():
    result = training_metrics([100, 200, 300], ftp_w=250, duration_s=3600)
    assert result["normalized_power_w"] == 239.1
    assert result["intensity_factor"] == 0.956
    assert result["tss"] == 91.5


def test_normalized_power_uses_fourth_power_average():
    assert normalized_power([100, 200, 300]) == 239.1


def test_fastapi_health_reports_database(tmp_path: Path, monkeypatch):
    from fastapi.testclient import TestClient
    monkeypatch.setenv("PERSONAL_HEALTH_HUB_DB", str(tmp_path / "api.sqlite3"))
    from app.main import create_app
    client = TestClient(create_app())
    response = client.get("/health")
    assert response.status_code == 200
    assert response.json()["database"] == "ok"

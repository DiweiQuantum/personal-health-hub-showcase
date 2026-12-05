"""Value-free hub status (2026-11-22)."""
import json
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app.db import Database
from app.garmin_ingest import main as ingest_main
from app.hub_status import build_status, write_status_file
from app.main import create_app

NOW = datetime(2026, 11, 22, 2, 0, tzinfo=timezone.utc)
READ = "r" * 43


@pytest.fixture
def env(tmp_path: Path):
    db = Database(tmp_path / "hub.sqlite3"); db.initialize()
    status = tmp_path / "status"; status.mkdir()
    garmin = tmp_path / "garmin"; (garmin / "indexes").mkdir(parents=True); (garmin / "raw").mkdir()
    yield db, status, garmin
    db.close()


def stamp(delta):
    return (NOW - delta).isoformat()


def write_all(status, garmin, *, backup=timedelta(hours=1), ingest=timedelta(minutes=10),
              sync=timedelta(minutes=20), ingest_ok=True, failures=()):
    write_status_file(status / "backup.json", {"last_run_at": stamp(backup), "ok": True})
    write_status_file(status / "garmin-ingest.json", {"last_run_at": stamp(ingest), "ok": ingest_ok})
    write_status_file(status / "archive.json", {"last_run_at": stamp(timedelta(hours=2)), "ok": True, "dropbox_available": True})
    (garmin / "indexes" / "sync_status.json").write_text(json.dumps(
        {"last_sync": (NOW - sync).astimezone(timezone(timedelta(hours=8))).isoformat(), "failures": list(failures)}))


def test_all_fresh_is_ok(env):
    db, status, garmin = env
    write_all(status, garmin)
    result = build_status(db.connection, status_dir=status, garmin_root=garmin, now=NOW)
    assert result["overall"] == "ok"
    assert {k: v["state"] for k, v in result["checks"].items()} == {"backup": "ok", "garmin_ingest": "ok", "garmin_sync": "ok", "archive": "ok"}
    assert result["checks"]["garmin_sync"]["age_minutes"] == 20


@pytest.mark.parametrize("kwargs,check", [
    ({"backup": timedelta(hours=27)}, "backup"),
    ({"ingest": timedelta(hours=3)}, "garmin_ingest"),
    ({"sync": timedelta(hours=4)}, "garmin_sync"),
])
def test_stale_jobs_degrade(env, kwargs, check):
    db, status, garmin = env
    write_all(status, garmin, **kwargs)
    result = build_status(db.connection, status_dir=status, garmin_root=garmin, now=NOW)
    assert result["checks"][check]["state"] == "stale"
    assert result["overall"] == "degraded"


def test_failures_are_failing(env):
    db, status, garmin = env
    write_all(status, garmin, ingest_ok=False)
    assert build_status(db.connection, status_dir=status, garmin_root=garmin, now=NOW)["overall"] == "failing"
    write_all(status, garmin, failures=[{"activity_id": "1", "error": "x"}])
    result = build_status(db.connection, status_dir=status, garmin_root=garmin, now=NOW)
    assert result["checks"]["garmin_sync"]["state"] == "failing"


def test_missing_files_are_unknown_not_ok(env):
    db, _, _ = env
    result = build_status(db.connection, status_dir=None, garmin_root=None, now=NOW)
    assert {v["state"] for v in result["checks"].values()} == {"unknown"}
    assert result["overall"] == "degraded"


def test_data_freshness_is_value_free(env):
    db, status, garmin = env
    db.connection.execute("INSERT INTO activities(source_system, source_record_id, activity_type, start_time_utc, average_hr_bpm)"
                          " VALUES ('garmin_fit','1','road_biking','2026-11-18T23:29:33+00:00', 147.0)")
    db.connection.execute("INSERT INTO activities(source_system, source_record_id, activity_type, start_time_utc)"
                          " VALUES ('intervals_icu','2','Ride','unknown')")
    db.connection.commit()
    result = build_status(db.connection, status_dir=status, garmin_root=garmin, now=NOW)
    sources = result["data"]["activities_by_source"]
    assert sources["garmin_fit"] == {"activities": 1, "latest_start_utc": "2026-11-18T23:29:33+00:00"}
    assert sources["intervals_icu"] == {"activities": 1, "latest_start_utc": None}
    assert "147" not in json.dumps(result)


def test_endpoint_requires_read_token_and_reads_env(env, monkeypatch, tmp_path):
    db, status, garmin = env
    write_all(status, garmin, backup=timedelta(0), ingest=timedelta(0), sync=timedelta(0))
    monkeypatch.setenv("PERSONAL_HEALTH_HUB_STATUS_DIR", str(status))
    monkeypatch.setenv("PERSONAL_HEALTH_HUB_GARMIN_ROOT", str(garmin))
    app = create_app(tmp_path / "hub.sqlite3", read_token=READ)
    client = TestClient(app)
    assert client.get("/api/hub/status").status_code == 401
    body = client.get("/api/hub/status", headers={"Authorization": f"Bearer {READ}"}).json()
    app.state.database.close()
    assert body["status_version"] == "hub-status-v1"
    assert set(body["checks"]) == {"backup", "garmin_ingest", "garmin_sync", "archive"}


def test_ingest_writes_status_file(env, tmp_path):
    db, status, garmin = env
    target = status / "garmin-ingest.json"
    assert ingest_main(["--db", str(tmp_path / "hub.sqlite3"), "--garmin-root", str(garmin),
                        "--status-file", str(target)]) == 0
    data = json.loads(target.read_text())
    assert data["ok"] is True and data["files_seen"] == 0 and "last_run_at" in data
    assert oct(target.stat().st_mode & 0o777) == "0o600"
    assert ingest_main(["--db", str(tmp_path / "missing.sqlite3"), "--garmin-root", str(garmin),
                        "--status-file", str(target)]) == 1
    assert json.loads(target.read_text())["ok"] is False


def test_archive_with_dropbox_unavailable_is_stale(env):
    db, status, garmin = env
    write_all(status, garmin)
    write_status_file(status / "archive.json", {"last_run_at": stamp(timedelta(hours=1)), "ok": True, "dropbox_available": False})
    result = build_status(db.connection, status_dir=status, garmin_root=garmin, now=NOW)
    assert result["checks"]["archive"] == {**result["checks"]["archive"], "state": "stale", "detail": "dropbox_unavailable"}
    assert result["overall"] == "degraded"


def test_analytics_error_in_ingest_is_failing(env):
    db, status, garmin = env
    write_all(status, garmin)
    write_status_file(status / "garmin-ingest.json", {"last_run_at": stamp(timedelta(minutes=10)), "ok": True,
                                                      "analytics_error": "l2:RuntimeError"})
    result = build_status(db.connection, status_dir=status, garmin_root=garmin, now=NOW)
    assert result["checks"]["garmin_ingest"]["state"] == "failing"
    assert result["checks"]["garmin_ingest"]["detail"] == "analytics_error"
    assert result["overall"] == "failing"


def test_optional_checks_intervals_and_healthkit_upload(env):
    db, status, garmin = env
    write_all(status, garmin)
    write_status_file(status / "intervals-ingest.json", {"last_run_at": stamp(timedelta(minutes=30)), "ok": True,
                                                         "skipped": "not_configured:key_missing"})
    result = build_status(db.connection, status_dir=status, garmin_root=garmin, now=NOW)
    assert result["optional_checks"]["intervals_sync"]["state"] == "not_configured"
    assert result["optional_checks"]["healthkit_upload"]["state"] in ("unknown",)
    assert result["overall"] == "ok"                                  # optional checks never change overall
    db.connection.execute("CREATE TABLE IF NOT EXISTS healthkit_raw_batches(request TEXT PRIMARY KEY, hash TEXT, ack_json TEXT,"
                          " committed_at TEXT)")
    db.connection.execute("INSERT INTO healthkit_raw_batches VALUES ('r','h','{}', ?)",
                          ((NOW - timedelta(hours=40)).strftime("%Y-%m-%d %H:%M:%S"),))
    db.connection.commit()
    result = build_status(db.connection, status_dir=status, garmin_root=garmin, now=NOW)
    assert result["optional_checks"]["healthkit_upload"]["state"] == "stale" and result["overall"] == "ok"
    from app.knowledge.brief import healthkit_sync_note
    assert "1.7 天没有同步" in healthkit_sync_note(db.connection, now=NOW)
    assert healthkit_sync_note(db.connection, now=NOW - timedelta(hours=10)) is None



def test_healthkit_raw_aggregate_is_cached_until_a_new_batch(tmp_path):
    import sqlite3
    from app.hub_status import _data_freshness
    con = sqlite3.connect(tmp_path / "h.sqlite3")
    con.executescript("""CREATE TABLE healthkit_raw_samples(type TEXT, uuid TEXT, part INTEGER, hash TEXT, snapshot TEXT,
        expected INTEGER, body_json TEXT, ingested_at TEXT);
        CREATE TABLE healthkit_raw_batches(request TEXT PRIMARY KEY, hash TEXT, ack_json TEXT, committed_at TEXT);""")
    con.execute("INSERT INTO healthkit_raw_samples VALUES ('t','u1',0,'h','s',1,'{}','2026-11-22 10:00:00')")
    con.execute("INSERT INTO healthkit_raw_batches VALUES ('r1','h','{}','2026-11-22 10:00:00')")
    con.commit()
    assert _data_freshness(con)["healthkit_raw"] == {"samples": 1, "latest_ingested_at": "2026-11-22 10:00:00"}
    con.execute("INSERT INTO healthkit_raw_samples VALUES ('t','u2',0,'h','s',1,'{}','2026-11-22 11:00:00')")
    con.commit()
    assert _data_freshness(con)["healthkit_raw"]["samples"] == 1          # same batch marker: cached
    con.execute("INSERT INTO healthkit_raw_batches VALUES ('r2','h','{}','2026-11-22 11:00:00')")
    con.commit()
    assert _data_freshness(con)["healthkit_raw"] == {"samples": 2, "latest_ingested_at": "2026-11-22 11:00:00"}
    con.close()

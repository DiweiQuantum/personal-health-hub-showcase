import sqlite3
from pathlib import Path

import pytest
from fastapi import FastAPI

from app.db import Database, SCHEMA
from app.healthkit import HealthKitStore
from app.healthkit.raw import register_raw_routes


def _legacy_database(path: Path) -> None:
    with sqlite3.connect(path) as connection:
        connection.executescript(SCHEMA)
        connection.execute("INSERT INTO schema_migrations(version) VALUES (1)")
        connection.execute(
            "INSERT INTO activities(source_system, source_record_id, activity_type, start_time_utc) VALUES (?, ?, ?, ?)",
            ("synthetic", "activity-1", "cycling", "2026-10-27T00:00:00Z"),
        )


def test_initialize_rejects_future_schema_without_backup_or_mutation(tmp_path: Path):
    path = tmp_path / "future.sqlite3"
    database = Database(path)
    database.initialize()
    database.connection.execute("INSERT INTO schema_migrations(version) VALUES (99)")
    database.connection.commit()
    database.close()

    with pytest.raises(RuntimeError, match="unsupported_schema_version"):
        Database(path).initialize()

    with sqlite3.connect(path) as connection:
        assert connection.execute("SELECT MAX(version) FROM schema_migrations").fetchone()[0] == 99
        assert not list(tmp_path.glob("future.sqlite3.backup-*.sqlite3"))


def test_backup_api_is_unique_wal_consistent_and_restorable(tmp_path: Path):
    path = tmp_path / "hub.sqlite3"
    database = Database(path)
    database.initialize()
    database.connection.execute(
        "INSERT INTO activities(source_system, source_record_id, activity_type, start_time_utc) VALUES (?, ?, ?, ?)",
        ("synthetic", "activity-1", "cycling", "2026-10-27T00:00:00Z"),
    )
    database.connection.commit()
    first = database.create_backup()
    second = database.create_backup()
    assert first != second
    assert first.stat().st_mode & 0o777 == 0o600
    assert second.stat().st_mode & 0o777 == 0o600
    database.close()

    for backup in (first, second):
        with sqlite3.connect(backup) as connection:
            assert connection.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
            assert connection.execute("SELECT COUNT(*) FROM activities").fetchone()[0] == 1


def test_standalone_sql_rejects_future_raw_schema(tmp_path: Path):
    path = tmp_path / "raw-future.sqlite3"
    migration = Path(__file__).parents[1] / "migrations" / "001_healthkit_raw.sql"
    with sqlite3.connect(path) as connection:
        connection.execute(
            "CREATE TABLE healthkit_raw_migrations(version INTEGER PRIMARY KEY, applied_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP)"
        )
        connection.execute("INSERT INTO healthkit_raw_migrations(version) VALUES (99)")
        connection.commit()
        with pytest.raises(sqlite3.IntegrityError):
            connection.executescript(migration.read_text())
        connection.rollback()
        assert not connection.execute(
            "SELECT 1 FROM sqlite_master WHERE name='healthkit_raw_samples'"
        ).fetchone()


def test_legacy_schema_migrates_once_and_preserves_rows(tmp_path: Path):
    path = tmp_path / "legacy.sqlite3"
    _legacy_database(path)
    database = Database(path)
    database.initialize()
    database.initialize()
    assert database.connection.execute("SELECT COUNT(*) FROM activities").fetchone()[0] == 1
    assert [row[0] for row in database.connection.execute("SELECT version FROM schema_migrations ORDER BY version")] == [1, 2, 3, 4]
    assert database.connection.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
    database.close()


def test_raw_migration_rolls_back_when_a_statement_fails(tmp_path: Path):
    connection = sqlite3.connect(tmp_path / "rollback.sqlite3")
    store = HealthKitStore(connection=connection)
    connection.set_authorizer(
        lambda action, *_: sqlite3.SQLITE_DENY if action == sqlite3.SQLITE_CREATE_VIEW else sqlite3.SQLITE_OK
    )
    with pytest.raises(sqlite3.DatabaseError):
        register_raw_routes(FastAPI(), store, lambda _token: None)
    connection.set_authorizer(None)
    assert not connection.execute(
        "SELECT 1 FROM sqlite_master WHERE name='healthkit_raw_samples'"
    ).fetchone()
    assert not connection.execute(
        "SELECT 1 FROM sqlite_master WHERE name='healthkit_raw_migrations'"
    ).fetchone()
    connection.close()


def test_production_app_does_not_run_raw_migration_by_default(tmp_path: Path):
    from app.main import create_app

    app = create_app(tmp_path / "production-default.sqlite3")
    assert not app.state.database.connection.execute(
        "SELECT 1 FROM sqlite_master WHERE name='healthkit_raw_migrations'"
    ).fetchone()


def test_raw_candidate_preflights_future_schema_before_compatibility_tables(tmp_path: Path):
    from app.main import create_app

    path = tmp_path / "raw-future-app.sqlite3"
    database = Database(path)
    database.initialize()
    database.connection.execute(
        "CREATE TABLE healthkit_raw_migrations(version INTEGER PRIMARY KEY, applied_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP)"
    )
    database.connection.execute("INSERT INTO healthkit_raw_migrations(version) VALUES (99)")
    database.connection.commit()
    before = database.connection.execute(
        "SELECT COUNT(*) FROM sqlite_master WHERE name='healthkit_samples'"
    ).fetchone()[0]
    database.close()

    with pytest.raises(ValueError, match="raw_schema_too_new"):
        create_app(path, enable_raw=True)
    with sqlite3.connect(path) as connection:
        assert connection.execute(
            "SELECT COUNT(*) FROM sqlite_master WHERE name='healthkit_samples'"
        ).fetchone()[0] == before


def test_fresh_database_records_all_supported_migrations(tmp_path: Path):
    database = Database(tmp_path / "fresh.sqlite3")
    database.initialize()

    assert [row[0] for row in database.connection.execute(
        "SELECT version FROM schema_migrations ORDER BY version"
    )] == [1, 2, 3, 4]
    assert database.connection.execute(
        "SELECT 1 FROM sqlite_master WHERE name='canonical_activity_groups'"
    ).fetchone()


def test_schema_v3_upgrades_to_v4_without_losing_existing_rows(tmp_path: Path):
    path = tmp_path / "v3.sqlite3"
    database = Database(path)
    database.initialize()
    database.connection.execute(
        "INSERT INTO activities(source_system, source_record_id, activity_type, start_time_utc) "
        "VALUES (?, ?, ?, ?)", ("garmin", "activity-1", "cycling", "2026-10-01T00:00:00Z")
    )
    database.connection.execute("DELETE FROM schema_migrations WHERE version=4")
    for table in (
        "canonical_activity_fields", "reconciliation_candidates",
        "activity_external_ids", "activity_file_fingerprints",
        "canonical_activity_members", "canonical_activity_groups",
    ):
        database.connection.execute(f"DROP TABLE {table}")
    database.connection.execute("DELETE FROM schema_migrations WHERE version=2")
    database.connection.commit()

    database.initialize()

    assert [row[0] for row in database.connection.execute(
        "SELECT version FROM schema_migrations ORDER BY version"
    )] == [1, 3, 4]
    assert database.connection.execute("SELECT COUNT(*) FROM activities").fetchone()[0] == 1
    assert database.connection.execute(
        "SELECT 1 FROM sqlite_master WHERE name='canonical_activity_fields'"
    ).fetchone()


def test_future_schema_is_rejected_without_schema_changes(tmp_path: Path):
    path = tmp_path / "future.sqlite3"
    database = Database(path)
    database.initialize()
    database.connection.execute("INSERT INTO schema_migrations(version) VALUES (5)")
    database.connection.commit()
    database.close()

    with pytest.raises(RuntimeError, match="unsupported_schema_version"):
        Database(path).initialize()


def test_v4_migration_failure_rolls_back_and_can_retry(tmp_path: Path, monkeypatch):
    import app.db as db_module

    path = tmp_path / "partial-v4.sqlite3"
    database = Database(path)
    database.initialize()
    database.connection.execute("DELETE FROM schema_migrations WHERE version=4")
    for table in (
        "canonical_activity_fields", "reconciliation_candidates",
        "activity_external_ids", "activity_file_fingerprints",
        "canonical_activity_members", "canonical_activity_groups",
    ):
        database.connection.execute(f"DROP TABLE {table}")
    database.connection.commit()
    monkeypatch.setattr(db_module, "MIGRATION_4", ("CREATE TABLE definitely_bad(",))

    with pytest.raises(sqlite3.OperationalError):
        database.initialize()
    assert database.connection.execute(
        "SELECT MAX(version) FROM schema_migrations"
    ).fetchone()[0] == 3
    assert not database.connection.execute(
        "SELECT 1 FROM sqlite_master WHERE name='canonical_activity_groups'"
    ).fetchone()

    monkeypatch.undo()
    database.initialize()
    assert database.connection.execute(
        "SELECT MAX(version) FROM schema_migrations"
    ).fetchone()[0] == 4

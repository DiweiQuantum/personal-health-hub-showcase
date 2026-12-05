from __future__ import annotations

import os
import sqlite3
import threading
import time
from datetime import datetime, timezone
from pathlib import Path

SCHEMA = """
PRAGMA foreign_keys = ON;
CREATE TABLE IF NOT EXISTS schema_migrations (version INTEGER PRIMARY KEY, applied_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP);
CREATE TABLE IF NOT EXISTS source_payloads (
 id INTEGER PRIMARY KEY, source_system TEXT NOT NULL, category TEXT NOT NULL,
 source_record_id TEXT, fetched_at TEXT NOT NULL, content_hash TEXT NOT NULL,
 schema_version TEXT NOT NULL, storage_ref TEXT, UNIQUE(source_system, category, content_hash)
);
CREATE TABLE IF NOT EXISTS sync_runs (
 id INTEGER PRIMARY KEY, source_system TEXT NOT NULL, category TEXT NOT NULL,
 requested_from TEXT, requested_to TEXT, cursor TEXT, status TEXT NOT NULL,
 records_seen INTEGER NOT NULL DEFAULT 0, records_written INTEGER NOT NULL DEFAULT 0,
 error_class TEXT, started_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP, finished_at TEXT
);
CREATE TABLE IF NOT EXISTS activities (
 id INTEGER PRIMARY KEY, source_system TEXT NOT NULL, source_record_id TEXT NOT NULL,
 source_revision TEXT NOT NULL DEFAULT '1', activity_type TEXT NOT NULL,
 start_time_utc TEXT NOT NULL, start_time_local TEXT, duration_s REAL, distance_m REAL,
 elevation_gain_m REAL, average_power_w REAL, normalized_power_w REAL,
 average_hr_bpm REAL, max_hr_bpm REAL, average_cadence_rpm REAL,
 quality_flags TEXT NOT NULL DEFAULT '[]', created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
 UNIQUE(source_system, source_record_id, source_revision)
);
CREATE TABLE IF NOT EXISTS activity_streams (
 id INTEGER PRIMARY KEY, activity_id INTEGER NOT NULL REFERENCES activities(id) ON DELETE CASCADE,
 stream_name TEXT NOT NULL, unit TEXT NOT NULL, time_basis TEXT NOT NULL,
 values_json TEXT NOT NULL, source_payload_id INTEGER REFERENCES source_payloads(id),
 UNIQUE(activity_id, stream_name, source_payload_id)
);
CREATE TABLE IF NOT EXISTS wellness_daily (
 id INTEGER PRIMARY KEY, date_local TEXT NOT NULL, metric_name TEXT NOT NULL, value REAL,
 unit TEXT, source_system TEXT NOT NULL, source_device TEXT, aggregation TEXT,
 quality_flags TEXT NOT NULL DEFAULT '[]', source_payload_id INTEGER REFERENCES source_payloads(id),
 UNIQUE(date_local, metric_name, source_system, source_device, aggregation)
);
CREATE TABLE IF NOT EXISTS fitness_daily (
 id INTEGER PRIMARY KEY, date_local TEXT NOT NULL, metric_name TEXT NOT NULL, value REAL,
 unit TEXT, source_system TEXT NOT NULL, definition_version TEXT NOT NULL,
 source_payload_id INTEGER REFERENCES source_payloads(id),
 UNIQUE(date_local, metric_name, source_system, definition_version)
);
CREATE TABLE IF NOT EXISTS athlete_settings_history (
 id INTEGER PRIMARY KEY, setting_name TEXT NOT NULL, value_json TEXT NOT NULL,
 unit TEXT, effective_from TEXT NOT NULL, effective_to TEXT, source_system TEXT NOT NULL,
 source_record_id TEXT, UNIQUE(setting_name, effective_from, source_system)
);
CREATE TABLE IF NOT EXISTS calendar_events (
 id INTEGER PRIMARY KEY, source_system TEXT NOT NULL, source_record_id TEXT NOT NULL,
 start_time_utc TEXT, end_time_utc TEXT, event_type TEXT, title TEXT, payload_json TEXT,
 UNIQUE(source_system, source_record_id)
);
CREATE TABLE IF NOT EXISTS metric_definitions (
 id INTEGER PRIMARY KEY, metric_name TEXT NOT NULL, version TEXT NOT NULL,
 formula TEXT NOT NULL, prerequisites TEXT NOT NULL, UNIQUE(metric_name, version)
);
CREATE TABLE IF NOT EXISTS ai_reports (
 id INTEGER PRIMARY KEY, report_type TEXT NOT NULL, report_date TEXT NOT NULL,
 data_cutoff TEXT NOT NULL, evidence_json TEXT NOT NULL, model_name TEXT,
 uncertainty TEXT NOT NULL, content TEXT NOT NULL, created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);
"""

HEALTHKIT_SCHEMA = """
CREATE TABLE IF NOT EXISTS healthkit_samples (
 id INTEGER PRIMARY KEY, source_record_id TEXT NOT NULL, source_revision TEXT NOT NULL,
 source_bundle_id TEXT, source_name TEXT, device_id TEXT, metric_type TEXT NOT NULL,
 start_time_utc TEXT NOT NULL, end_time_utc TEXT NOT NULL, timezone TEXT NOT NULL,
 value REAL NOT NULL, unit TEXT NOT NULL, metadata_json TEXT NOT NULL,
 ingested_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
 UNIQUE(source_record_id, source_revision)
);
CREATE TABLE IF NOT EXISTS healthkit_deletions (
 source_record_id TEXT PRIMARY KEY, deleted_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);
"""

MIGRATION_2 = (
    """CREATE TABLE IF NOT EXISTS sync_windows (
        id INTEGER PRIMARY KEY, endpoint TEXT NOT NULL, range_from TEXT NOT NULL,
        range_to TEXT NOT NULL, status TEXT NOT NULL, payload_hash TEXT,
        records_seen INTEGER NOT NULL DEFAULT 0, retries INTEGER NOT NULL DEFAULT 0,
        error_code TEXT, checkpoint TEXT, started_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
        finished_at TEXT, UNIQUE(endpoint, range_from, range_to)
    )""",
    """CREATE TABLE IF NOT EXISTS provider_records (
        id INTEGER PRIMARY KEY, category TEXT NOT NULL, provider_id TEXT NOT NULL,
        content_hash TEXT NOT NULL, payload_id INTEGER REFERENCES source_payloads(id),
        normalized_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
        UNIQUE(category, provider_id, content_hash)
    )""",
    """CREATE TABLE IF NOT EXISTS provider_sync_state (
        provider TEXT NOT NULL, category TEXT NOT NULL, state_json TEXT NOT NULL,
        updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
        PRIMARY KEY(provider, category)
    )""",
    """CREATE TABLE IF NOT EXISTS reconciliation_mappings (
        id INTEGER PRIMARY KEY, canonical_activity_id INTEGER REFERENCES activities(id),
        source_system TEXT NOT NULL, source_record_id TEXT NOT NULL,
        confidence TEXT NOT NULL, reason TEXT NOT NULL,
        UNIQUE(source_system, source_record_id)
    )""",
    """CREATE TABLE IF NOT EXISTS reconciliation_conflicts (
        id INTEGER PRIMARY KEY, source_a TEXT NOT NULL, record_a TEXT NOT NULL,
        source_b TEXT NOT NULL, record_b TEXT NOT NULL, reason TEXT NOT NULL,
        created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
    )""",
)

MIGRATION_4 = (
    """CREATE TABLE IF NOT EXISTS canonical_activity_groups (
        id INTEGER PRIMARY KEY, group_key TEXT NOT NULL UNIQUE, rule_version TEXT NOT NULL,
        evidence_json TEXT NOT NULL DEFAULT '{}', status TEXT NOT NULL DEFAULT 'resolved',
        created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
    )""",
    """CREATE TABLE IF NOT EXISTS canonical_activity_members (
        group_id INTEGER NOT NULL REFERENCES canonical_activity_groups(id) ON DELETE CASCADE,
        activity_id INTEGER NOT NULL REFERENCES activities(id) ON DELETE CASCADE,
        confidence TEXT NOT NULL, reason TEXT NOT NULL,
        PRIMARY KEY(group_id, activity_id), UNIQUE(activity_id)
    )""",
    """CREATE TABLE IF NOT EXISTS activity_file_fingerprints (
        activity_id INTEGER NOT NULL REFERENCES activities(id) ON DELETE CASCADE,
        source_payload_id INTEGER REFERENCES source_payloads(id), raw_sha256 TEXT NOT NULL,
        content_sha256 TEXT NOT NULL, format TEXT NOT NULL,
        PRIMARY KEY(activity_id, raw_sha256)
    )""",
    """CREATE TABLE IF NOT EXISTS activity_external_ids (
        activity_id INTEGER NOT NULL REFERENCES activities(id) ON DELETE CASCADE,
        namespace TEXT NOT NULL, external_id TEXT NOT NULL, relation TEXT NOT NULL,
        evidence TEXT NOT NULL, PRIMARY KEY(activity_id, namespace, external_id)
    )""",
    """CREATE TABLE IF NOT EXISTS reconciliation_candidates (
        id INTEGER PRIMARY KEY,
        activity_a_id INTEGER NOT NULL REFERENCES activities(id) ON DELETE CASCADE,
        activity_b_id INTEGER NOT NULL REFERENCES activities(id) ON DELETE CASCADE,
        confidence TEXT NOT NULL, reason TEXT NOT NULL, rule_version TEXT NOT NULL,
        evidence_json TEXT NOT NULL, status TEXT NOT NULL,
        UNIQUE(activity_a_id, activity_b_id, rule_version)
    )""",
    """CREATE TABLE IF NOT EXISTS canonical_activity_fields (
        group_id INTEGER NOT NULL REFERENCES canonical_activity_groups(id) ON DELETE CASCADE,
        field_name TEXT NOT NULL, value_json TEXT NOT NULL,
        source_activity_id INTEGER NOT NULL REFERENCES activities(id), source_system TEXT NOT NULL,
        reason TEXT NOT NULL, PRIMARY KEY(group_id, field_name)
    )""",
    "CREATE INDEX IF NOT EXISTS idx_activities_canonical_time ON activities(start_time_utc)",
)

REQUIRED_V2_TABLES = frozenset({
    "sync_windows", "provider_records", "provider_sync_state",
    "reconciliation_mappings", "reconciliation_conflicts",
})
REQUIRED_V4_TABLES = frozenset({
    "canonical_activity_groups", "canonical_activity_members",
    "activity_file_fingerprints", "activity_external_ids",
    "reconciliation_candidates", "canonical_activity_fields",
})
SUPPORTED_SCHEMA_VERSIONS = frozenset({1, 2, 3, 4})


def _execute_script_atomic(connection: sqlite3.Connection, script: str) -> None:
    """Execute a semicolon-terminated schema script in the caller's transaction."""
    statement = ""
    for line in script.splitlines(keepends=True):
        statement += line
        if sqlite3.complete_statement(statement):
            connection.execute(statement)
            statement = ""
    if statement.strip():
        connection.execute(statement)

class PerThreadConnection:
    """Connection-like object for the read API: every worker thread gets its own sqlite3 connection
    to the same file (WAL), opened on first use and reused by later requests on that thread.

    One sqlite3 connection shared by concurrent requests interleaves cursors: under parallel page loads
    that surfaced as "bad parameter or other API misuse", None rows and truncated JSON (2026-11-23).
    HealthKit ingestion keeps Database.connection behind its own lock and is unaffected.
    """

    def __init__(self, path: str | Path, row_factory=sqlite3.Row):
        object.__setattr__(self, "_path", str(path))
        object.__setattr__(self, "_row_factory", row_factory)
        object.__setattr__(self, "_local", threading.local())
        object.__setattr__(self, "_all", [])
        object.__setattr__(self, "_all_lock", threading.Lock())

    def _conn(self) -> sqlite3.Connection:
        conn = getattr(self._local, "conn", None)
        if conn is None:
            conn = sqlite3.connect(self._path, timeout=30, check_same_thread=False)
            conn.row_factory = self._row_factory
            conn.execute("PRAGMA busy_timeout=30000")
            conn.execute("PRAGMA foreign_keys=ON")
            self._local.conn = conn
            with self._all_lock:
                # close connections of worker threads that have exited (bounded pool in production,
                # but short-lived threads must not leak file handles)
                alive = []
                for thread, old in self._all:
                    if thread.is_alive():
                        alive.append((thread, old))
                    else:
                        try:
                            old.close()
                        except sqlite3.Error:
                            pass
                alive.append((threading.current_thread(), conn))
                self._all[:] = alive
        return conn

    def __getattr__(self, name):
        return getattr(self._conn(), name)

    def __setattr__(self, name, value):
        setattr(self._conn(), name, value)

    def __enter__(self):
        return self._conn().__enter__()

    def __exit__(self, *exc):
        return self._conn().__exit__(*exc)

    def close_all(self) -> None:
        with self._all_lock:
            for _, conn in self._all:
                try:
                    conn.close()
                except sqlite3.Error:
                    pass
            self._all.clear()


class Database:
    def __init__(self, path: str | Path):
        self.path = Path(path).expanduser()
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.connection = sqlite3.connect(self.path, check_same_thread=False)
        self.connection.row_factory = sqlite3.Row
        self.connection.execute("PRAGMA foreign_keys=ON")
        self.connection.execute("PRAGMA journal_mode=WAL")

    def initialize(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        has_migrations = self.connection.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='schema_migrations'"
        ).fetchone()
        current = 0
        if has_migrations:
            current = self.connection.execute(
                "SELECT COALESCE(MAX(version), 0) FROM schema_migrations"
            ).fetchone()[0]
            if current > max(SUPPORTED_SCHEMA_VERSIONS):
                raise RuntimeError("unsupported_schema_version")
            # Snapshot only when a migration is about to run. A full copy on every start cost
            # 2-4 min and 2.7 GB per restart once the database grew (2026-11-23); deploys take
            # their own snapshot first (backup.py --predeploy) and backup.py runs daily.
            if current < max(SUPPORTED_SCHEMA_VERSIONS):
                self._create_backup()

        if current == 0:
            self.connection.execute("BEGIN IMMEDIATE")
            try:
                _execute_script_atomic(self.connection, SCHEMA)
                self.connection.execute("INSERT INTO schema_migrations(version) VALUES (1)")
            except Exception:
                self.connection.rollback()
                raise
            else:
                self.connection.commit()
            current = 1

        if current < 2:
            self.connection.execute("BEGIN IMMEDIATE")
            try:
                for statement in MIGRATION_2:
                    self.connection.execute(statement)
                self.connection.execute("INSERT INTO schema_migrations(version) VALUES (2)")
            except Exception:
                self.connection.rollback()
                raise
            else:
                self.connection.commit()
            current = 2

        if current < 3:
            self.connection.execute("BEGIN IMMEDIATE")
            try:
                _execute_script_atomic(self.connection, HEALTHKIT_SCHEMA)
                self.connection.execute("INSERT INTO schema_migrations(version) VALUES (3)")
            except Exception:
                self.connection.rollback()
                raise
            else:
                self.connection.commit()
            current = 3

        if current < 4:
            self.connection.execute("BEGIN IMMEDIATE")
            try:
                columns = {
                    row[1] for row in self.connection.execute("PRAGMA table_info(activities)")
                }
                if "acquisition_source" not in columns:
                    self.connection.execute(
                        "ALTER TABLE activities ADD COLUMN acquisition_source TEXT NOT NULL DEFAULT 'unknown'"
                    )
                if "source_device" not in columns:
                    self.connection.execute(
                        "ALTER TABLE activities ADD COLUMN source_device TEXT NOT NULL DEFAULT 'unknown'"
                    )
                for statement in MIGRATION_4:
                    self.connection.execute(statement)
                self.connection.execute("INSERT INTO schema_migrations(version) VALUES (4)")
            except Exception:
                self.connection.rollback()
                raise
            else:
                self.connection.commit()

        tables = {
            row[0] for row in self.connection.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            )
        }
        latest = self.connection.execute(
            "SELECT COALESCE(MAX(version), 0) FROM schema_migrations"
        ).fetchone()[0]
        if latest >= 2 and not REQUIRED_V2_TABLES <= tables:
            raise RuntimeError("schema_version_mismatch")
        columns = {
            row[1] for row in self.connection.execute("PRAGMA table_info(activities)")
        }
        if latest >= 4 and (
            not REQUIRED_V4_TABLES <= tables
            or not {"acquisition_source", "source_device"} <= columns
        ):
            raise RuntimeError("schema_version_mismatch")

    def _create_backup(self) -> Path:
        """Create a unique, integrity-checked SQLite Backup API snapshot."""
        stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")
        for attempt in range(100):
            backup = self.path.with_name(
                f"{self.path.name}.backup-{stamp}-{time.time_ns()}-{attempt}.sqlite3"
            )
            try:
                fd = os.open(backup, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
            except FileExistsError:
                continue
            os.close(fd)
            try:
                with sqlite3.connect(backup) as target:
                    self.connection.backup(target)
                    check = target.execute("PRAGMA integrity_check").fetchone()[0]
                    if check != "ok":
                        raise RuntimeError("backup_integrity_check_failed")
                os.chmod(backup, 0o600)
                return backup
            except Exception:
                for sidecar in (backup, Path(str(backup) + "-wal"), Path(str(backup) + "-shm")):
                    sidecar.unlink(missing_ok=True)
                raise
        raise RuntimeError("backup_path_collision")

    def create_backup(self) -> Path:
        """Public preflight hook for an explicit Backup API snapshot."""
        return self._create_backup()

    def reader(self) -> PerThreadConnection:
        """A per-thread connection for read routes; closed together with this database."""
        reader = PerThreadConnection(self.path)
        self.__dict__.setdefault("_readers", []).append(reader)
        return reader

    def close(self) -> None:
        for reader in self.__dict__.get("_readers", []):
            reader.close_all()
        self.connection.close()

from __future__ import annotations

import hmac
import json
import math
import os
import sqlite3
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from fastapi import FastAPI, Header, HTTPException
from pydantic import AliasChoices, BaseModel, Field, field_validator

ALLOWED_METRICS = {
    "sleepAnalysis",
    "heartRateVariabilitySDNN",
    "restingHeartRate",
    "heartRate",
    "respiratoryRate",
    "oxygenSaturation",
}
SLEEP_STAGES = {"inBed", "awake", "rem", "core", "deep", "asleep"}


class HealthKitSample(BaseModel):
    source_record_id: str = Field(
        validation_alias=AliasChoices("source_record_id", "id"), min_length=1, max_length=256
    )
    source_revision: str = Field(
        default="1", validation_alias=AliasChoices("source_revision", "revision"), min_length=1, max_length=128
    )
    source_bundle_id: str | None = Field(
        default=None, validation_alias=AliasChoices("source_bundle_id", "sourceBundleID"), max_length=256
    )
    source_name: str | None = Field(
        default=None, validation_alias=AliasChoices("source_name", "sourceName"), max_length=256
    )
    device_id: str | None = Field(default=None, validation_alias=AliasChoices("device_id", "deviceName"), max_length=256)
    metric_type: str = Field(validation_alias=AliasChoices("metric_type", "metricType"))
    start_time: datetime = Field(validation_alias=AliasChoices("start_time", "start"))
    end_time: datetime = Field(validation_alias=AliasChoices("end_time", "end"))
    timezone: str = Field(min_length=1, max_length=64)
    value: float
    unit: str = Field(min_length=1, max_length=64)
    metadata: dict[str, Any] = Field(default_factory=dict)

    @field_validator("metric_type")
    @classmethod
    def metric_allowed(cls, value: str) -> str:
        if value not in ALLOWED_METRICS:
            raise ValueError("unsupported metric_type")
        return value

    @field_validator("value")
    @classmethod
    def value_finite(cls, value: float) -> float:
        if not math.isfinite(value):
            raise ValueError("value must be finite")
        return value

    @field_validator("metadata")
    @classmethod
    def metadata_bounded(cls, value: dict[str, Any]) -> dict[str, Any]:
        if len(value) > 64 or len(json.dumps(value, separators=(",", ":"), ensure_ascii=False)) > 16_384:
            raise ValueError("metadata too large")
        return value

    def model_post_init(self, __context: Any) -> None:
        if self.end_time < self.start_time:
            raise ValueError("end_time must not precede start_time")
        if self.metric_type == "sleepAnalysis" and self.metadata.get("sleep_stage") not in SLEEP_STAGES:
            raise ValueError("sleepAnalysis requires recognized sleep_stage")


class SampleBatch(BaseModel):
    samples: list[HealthKitSample] = Field(min_length=1, max_length=500)


class DeletionBatch(BaseModel):
    source_record_ids: list[str] = Field(min_length=1, max_length=500)


class TombstonedSampleError(ValueError):
    """Raised when a deleted HealthKit object is replayed."""


class HealthKitStore:
    def __init__(self, path: str | Path | None = None, connection: sqlite3.Connection | None = None):
        self._owns_connection = connection is None
        if connection is None:
            if path is None:
                raise ValueError("path or connection is required")
            self.path = Path(path).expanduser()
            self.path.parent.mkdir(parents=True, exist_ok=True)
            self.connection = sqlite3.connect(self.path, check_same_thread=False)
        else:
            self.path = None
            self.connection = connection
        self.connection.row_factory = sqlite3.Row
        self._lock = threading.RLock()
        self.connection.execute("PRAGMA foreign_keys=ON")
        self.connection.execute("PRAGMA journal_mode=WAL")
        self.connection.executescript(
            """
            CREATE TABLE IF NOT EXISTS healthkit_samples (
                id INTEGER PRIMARY KEY,
                source_record_id TEXT NOT NULL,
                source_revision TEXT NOT NULL,
                source_bundle_id TEXT,
                source_name TEXT,
                device_id TEXT,
                metric_type TEXT NOT NULL,
                start_time_utc TEXT NOT NULL,
                end_time_utc TEXT NOT NULL,
                timezone TEXT NOT NULL,
                value REAL NOT NULL,
                unit TEXT NOT NULL,
                metadata_json TEXT NOT NULL,
                ingested_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                UNIQUE(source_record_id, source_revision)
            );
            CREATE TABLE IF NOT EXISTS healthkit_deletions (
                source_record_id TEXT PRIMARY KEY,
                deleted_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
            );
            """
        )
        self.connection.commit()

    def insert_samples(self, samples: list[HealthKitSample]) -> dict[str, Any]:
        with self._lock, self.connection:
            tombstoned = self.connection.execute(
                "SELECT source_record_id FROM healthkit_deletions WHERE source_record_id IN ({})".format(",".join("?" for _ in samples)),
                [sample.source_record_id for sample in samples],
            ).fetchone()
            if tombstoned:
                raise TombstonedSampleError(tombstoned[0])
            accepted = duplicates = 0
            ids: list[str] = []
            for sample in samples:
                payload = sample.model_dump(mode="json")
                cur = self.connection.execute(
                    """INSERT OR IGNORE INTO healthkit_samples
                    (source_record_id, source_revision, source_bundle_id, source_name, device_id,
                     metric_type, start_time_utc, end_time_utc, timezone, value, unit, metadata_json)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                    (
                        sample.source_record_id, sample.source_revision, sample.source_bundle_id,
                        sample.source_name, sample.device_id, sample.metric_type,
                        sample.start_time.astimezone(timezone.utc).isoformat(), sample.end_time.astimezone(timezone.utc).isoformat(),
                        sample.timezone, sample.value, sample.unit,
                        json.dumps(payload["metadata"], separators=(",", ":"), sort_keys=True),
                    ),
                )
                if cur.rowcount:
                    accepted += 1
                    ids.append(sample.source_record_id)
                else:
                    duplicates += 1
            return {"accepted": accepted, "duplicates": duplicates, "rejected": 0, "ids": ids}

    def delete_samples(self, source_record_ids: list[str]) -> dict[str, int]:
        with self._lock, self.connection:
            changed = 0
            for record_id in source_record_ids:
                cur = self.connection.execute(
                    "INSERT OR IGNORE INTO healthkit_deletions(source_record_id) VALUES (?)", (record_id,)
                )
                changed += int(cur.rowcount > 0)
            return {"deleted": changed, "duplicates": len(source_record_ids) - changed}

    def status(self) -> dict[str, Any]:
        samples = self.connection.execute("SELECT COUNT(*) FROM healthkit_samples").fetchone()[0]
        deletions = self.connection.execute("SELECT COUNT(*) FROM healthkit_deletions").fetchone()[0]
        last = self.connection.execute("SELECT MAX(ingested_at) FROM healthkit_samples").fetchone()[0]
        return {"status": "ok", "samples": samples, "deletions": deletions, "last_ingested_at": last}


def register_healthkit_routes(
    app: FastAPI,
    store: HealthKitStore,
    expected_token: str | None = None,
    *,
    enable_raw: bool = False,
    on_raw_commit=None,
    raw_commit_types=frozenset(),
) -> None:
    token = expected_token if expected_token is not None else os.environ.get("HEALTHKIT_INGESTION_TOKEN", "")

    def require_token(provided: str | None) -> None:
        if not token or not provided or not hmac.compare_digest(provided.encode(), token.encode()):
            raise HTTPException(status_code=401, detail="unauthorized")

    if enable_raw:
        from .raw import register_raw_routes
        register_raw_routes(app, store, require_token, on_commit=on_raw_commit, commit_types=raw_commit_types)

    @app.get("/api/v1/healthkit/status")
    def status(x_healthkit_token: str | None = Header(default=None)) -> dict[str, Any]:
        require_token(x_healthkit_token)
        return store.status()

    @app.post("/api/v1/healthkit/samples")
    def samples(batch: SampleBatch, x_healthkit_token: str | None = Header(default=None)) -> dict[str, Any]:
        require_token(x_healthkit_token)
        try:
            return store.insert_samples(batch.samples)
        except TombstonedSampleError as exc:
            raise HTTPException(status_code=409, detail="sample_tombstoned") from exc

    @app.post("/api/v1/healthkit/deletions")
    def deletions(batch: DeletionBatch, x_healthkit_token: str | None = Header(default=None)) -> dict[str, int]:
        require_token(x_healthkit_token)
        return store.delete_samples(batch.source_record_ids)


def create_healthkit_app(db_path: str | Path, expected_token: str | None = None) -> FastAPI:
    store = HealthKitStore(path=db_path)
    app = FastAPI(title="Personal Health Hub HealthKit Ingestion", version="0.1.0")
    app.state.healthkit_store = store
    register_healthkit_routes(app, store, expected_token, enable_raw=True)

    @app.get("/health")
    def health() -> dict[str, str]:
        return {"status": "ok"}

    return app

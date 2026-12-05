"""Additive raw-sample protocol; uses the existing HealthKit connection and lock."""
from __future__ import annotations
import base64
import hashlib
import json
import logging
import math
import re
from pathlib import Path
from typing import Literal
from uuid import UUID
from fastapi import HTTPException, Request
from pydantic import BaseModel, ConfigDict, Field, ValidationError, model_validator

from ..db import _execute_script_atomic
from ..raw_archive import RawArchive

TYPES = json.loads(Path(__file__).with_name('raw_types.json').read_text())
UUID_TYPES = {type_id for type_id, spec in TYPES.items() if spec['kind'] != 'activitySummary'}
# Records per raw batch; raw payload stays <= 1,000,000 bytes. Raised from 64 on 2026-11-22.
MAX_RAW_BATCH_RECORDS = 500
SAFE_METADATA = {'HKTimeZone', 'HKWasUserEntered', 'HKMetadataKeySyncVersion', 'HKSyncVersion',
                 'HKHeartRateMotionContext', 'HKBloodGlucoseMealTime', 'syncIdentifierSHA256', 'calendarDay', 'ecgLead',
                 # HealthKit's own key strings as sent by iOS (seen on device 2026-11-22; the short form above
                 # never matched HKMetadataKeyHeartRateMotionContext and rejected every Apple Watch heart-rate batch).
                 'HKMetadataKeyHeartRateMotionContext', 'HKMetadataKeyBloodGlucoseMealTime',
                 'HKMetadataKeyTimeZone', 'HKMetadataKeyWasUserEntered'}

class RawSizeLimit:
    def __init__(self, app): self.app = app
    async def __call__(self, scope, receive, send):
        if scope['type'] != 'http' or scope.get('path') != '/api/v1/healthkit/raw-batches':
            return await self.app(scope, receive, send)
        chunks = []; size = 0
        while True:
            message = await receive()
            if message['type'] == 'http.disconnect': return
            size += len(message.get('body', b''))
            if size > 1_500_000:
                await send({'type':'http.response.start','status':413,'headers':[(b'content-type',b'application/json')]})
                return await send({'type':'http.response.body','body':b'{"detail":"batch_too_large"}'})
            chunks.append(message)
            if not message.get('more_body'): break
        async def replay():
            if chunks: return chunks.pop(0)
            return {'type':'http.request','body':b'','more_body':False}
        await self.app(scope,replay,send)

def _reject_duplicate_json_keys(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate_json_key")
        result[key] = value
    return result

def _strict_hyphenated_uuid(value):
    if not isinstance(value, str) or not re.fullmatch(
            r'[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}', value):
        raise ValueError('invalid_uuid')
    try:
        return UUID(value)
    except ValueError:
        raise ValueError('invalid_uuid') from None


class Strict(BaseModel):
    model_config = ConfigDict(extra='forbid', allow_inf_nan=False,strict=True)

class Source(Strict):
    name: str = Field(max_length=256)
    bundle: str = Field(max_length=256)
    appVersion: str | None = Field(default=None,max_length=256)
    productType: str | None = Field(default=None,max_length=256)
    osVersion: str = Field(max_length=128)
    manufacturer: str | None = Field(default=None,max_length=256)
    model: str | None = Field(default=None,max_length=256)
    hardwareVersion: str | None = Field(default=None,max_length=256)
    softwareVersion: str | None = Field(default=None,max_length=256)

class Point(Strict):
    time: float
    end: float | None = None
    value: float | None = None
    gap: bool | None = None
    latitude: float | None = None
    longitude: float | None = None
    altitude: float | None = None
    horizontalAccuracy: float | None = None
    verticalAccuracy: float | None = None
    speed: float | None = None
    course: float | None = None
    event: int | None = None
    channel: str | None = Field(default=None,max_length=64)
    relationshipID: str | None = Field(default=None,max_length=128)

class Record(Strict):
    schemaVersion: Literal[1]
    id: str = Field(min_length=1,max_length=128)
    typeID: str = Field(max_length=128)
    kind: str
    part: int = Field(ge=-1,le=10_000_000)
    recordVersion: Literal[1]
    snapshotHash: str = Field(pattern=r"^[0-9a-f]{64}$")
    snapshotParts: int = Field(ge=1,le=10_000_000)
    pointTimeBasis: Literal["utcEpochSeconds","secondsSinceSampleStart"] = "utcEpochSeconds"
    start: float | None = None
    end: float | None = None
    value: float | None = None
    categoryValue: int | None = None
    canonicalUnit: str | None = Field(default=None,max_length=64)
    originalUnit: str | None = Field(default=None,max_length=64)
    timezone: str | None = Field(default=None,max_length=128)
    source: Source | None = None
    metadata: dict[str,str] = Field(default_factory=dict,max_length=16)
    attributes: dict[str,float] = Field(default_factory=dict,max_length=512)
    points: list[Point] = Field(default_factory=list,max_length=256)
    deleted: bool
    privateLocation: bool

    @model_validator(mode='after')
    def valid(self):
        spec=TYPES.get(self.typeID)
        if not spec or self.kind != spec['kind']: raise ValueError('unsupported_type')
        if self.privateLocation or self.kind == 'route': raise ValueError('location_requires_separate_protocol')
        if self.kind != 'activitySummary':
            object.__setattr__(self, 'id', str(UUID(self.id)))
        elif not re.fullmatch(r'activity-summary:\d{4}-\d{1,2}-\d{1,2}',self.id): raise ValueError('invalid_summary_id')
        if self.end is not None and self.start is not None and self.end < self.start: raise ValueError('invalid_time')
        if self.deleted != (self.part == -1): raise ValueError('invalid_tombstone')
        if self.part >= self.snapshotParts: raise ValueError('invalid_part_index')
        if self.part > 0 and not self.points: raise ValueError('empty_series_chunk')
        if any(k not in SAFE_METADATA or len(v)>256 for k,v in self.metadata.items()): raise ValueError('unsafe_metadata')
        if any(len(k)>256 for k in self.attributes): raise ValueError('oversized_attribute')
        if any(p.latitude is not None or p.longitude is not None or p.altitude is not None for p in self.points): raise ValueError('unexpected_location')
        if self.kind=='quantity' and not self.deleted and self.part==0:
            if self.value is None or self.canonicalUnit!=spec['unit']: raise ValueError('quantity_unit_mismatch')
        if self.kind=='category' and not self.deleted and self.categoryValue is None: raise ValueError('missing_category_value')
        return self


def _normalise_existing_uuid_identities(connection):
    """Canonicalize legacy UUID casing, refusing ambiguous old identities."""
    for table in ('healthkit_raw_samples', 'healthkit_raw_tombstones'):
        for type_id in UUID_TYPES:
            rows = connection.execute(
                f'SELECT DISTINCT uuid FROM {table} WHERE type=? ORDER BY uuid', (type_id,)
            ).fetchall()
            groups = {}
            for (value,) in rows:
                try:
                    canonical = str(UUID(value))
                except (ValueError, TypeError):
                    raise ValueError('raw_identity_conflict') from None
                groups.setdefault(canonical, set()).add(value)
            for canonical, values in groups.items():
                if len(values) > 1:
                    raise ValueError('raw_identity_conflict')
                value = next(iter(values))
                if value != canonical:
                    connection.execute(
                        f'UPDATE {table} SET uuid=? WHERE type=? AND uuid=?',
                        (canonical, type_id, value),
                    )

class Envelope(Strict):
    model_config=ConfigDict(extra="forbid",allow_inf_nan=False,strict=False)
    schema_version: Literal[1]
    request_id: UUID
    payload_sha256: str = Field(pattern=r'^[0-9a-f]{64}$')
    payload_base64: str = Field(max_length=1_400_000)

MIGRATION = '''
BEGIN IMMEDIATE;
CREATE TABLE IF NOT EXISTS healthkit_raw_migrations(version INTEGER PRIMARY KEY,applied_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP);
CREATE TEMP TABLE healthkit_raw_schema_guard(ok INTEGER NOT NULL CHECK(ok=1));
INSERT INTO healthkit_raw_schema_guard(ok)
SELECT CASE WHEN COALESCE(MAX(version),0) <= 1 THEN 1 ELSE 0 END FROM healthkit_raw_migrations;
DROP TABLE healthkit_raw_schema_guard;
CREATE TABLE IF NOT EXISTS healthkit_raw_samples(type TEXT NOT NULL,uuid TEXT NOT NULL,part INTEGER NOT NULL,hash TEXT NOT NULL,snapshot TEXT NOT NULL,expected INTEGER NOT NULL,body_json TEXT NOT NULL,ingested_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,PRIMARY KEY(type,uuid,part,hash));
CREATE TABLE IF NOT EXISTS healthkit_raw_tombstones(type TEXT NOT NULL,uuid TEXT NOT NULL,deleted_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,PRIMARY KEY(type,uuid));
CREATE TABLE IF NOT EXISTS healthkit_raw_batches(request TEXT PRIMARY KEY,hash TEXT NOT NULL,ack_json TEXT NOT NULL,committed_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP);
CREATE VIEW IF NOT EXISTS healthkit_raw_complete_snapshots AS
SELECT s.type,s.uuid,s.snapshot,MAX(s.rowid) AS committed_sequence FROM healthkit_raw_samples s
WHERE s.part>=0 AND NOT EXISTS(SELECT 1 FROM healthkit_raw_tombstones t WHERE t.type=s.type AND t.uuid=s.uuid)
GROUP BY s.type,s.uuid,s.snapshot HAVING COUNT(DISTINCT s.part)=MAX(s.expected);
INSERT OR IGNORE INTO healthkit_raw_migrations(version) VALUES(1);
COMMIT;
'''

def ensure_supported_raw_schema(connection):
    """Reject a future raw schema before any compatibility tables are touched."""
    exists = connection.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='healthkit_raw_migrations'"
    ).fetchone()
    if exists and connection.execute(
        'SELECT COALESCE(MAX(version),0) FROM healthkit_raw_migrations'
    ).fetchone()[0] > 1:
        raise ValueError('raw_schema_too_new')

def _visible_body(connection, identity):
    # Scope grouping to a single indexed identity; never aggregate the archive
    # view for each sample in an upload.
    row = connection.execute('''SELECT s.body_json FROM healthkit_raw_samples s
        WHERE s.type=? AND s.uuid=? AND s.part=0
        AND NOT EXISTS(SELECT 1 FROM healthkit_raw_tombstones t WHERE t.type=s.type AND t.uuid=s.uuid)
        AND s.snapshot=(SELECT c.snapshot FROM healthkit_raw_samples c
                        WHERE c.type=? AND c.uuid=? AND c.part>=0
                        GROUP BY c.snapshot HAVING COUNT(DISTINCT c.part)=MAX(c.expected)
                        ORDER BY MAX(c.rowid) DESC LIMIT 1)
        LIMIT 1''', (*identity, *identity)).fetchone()
    return row[0] if row else None


def register_raw_routes(app, store, require_token, on_commit=None, commit_types=frozenset()):
    with store._lock:
        ensure_supported_raw_schema(store.connection)
        store.connection.execute('PRAGMA synchronous=FULL')
        store.connection.execute('BEGIN IMMEDIATE')
        try:
            _execute_script_atomic(store.connection, MIGRATION.replace('BEGIN IMMEDIATE;', '').replace('COMMIT;', ''))
            _normalise_existing_uuid_identities(store.connection)
        except Exception:
            store.connection.rollback()
            raise
        else:
            store.connection.commit()
    app.add_middleware(RawSizeLimit)

    @app.post('/api/v1/healthkit/raw-batches')
    async def ingest(request: Request):
        require_token(request.headers.get('x-healthkit-token'))
        try:
            document=json.loads(
                await request.body(), object_pairs_hook=_reject_duplicate_json_keys
            )
            if not isinstance(document, dict):
                raise ValueError('invalid_envelope')
            request_uuid=_strict_hyphenated_uuid(document.get('request_id'))
            envelope=Envelope.model_validate(document)
            request_id=str(request_uuid)
            header_uuid=_strict_hyphenated_uuid(request.headers.get('x-request-id'))
            if header_uuid != request_uuid:
                raise ValueError('request_mismatch')
            raw=base64.b64decode(envelope.payload_base64,validate=True)
            if len(raw)>1_000_000 or hashlib.sha256(raw).hexdigest()!=envelope.payload_sha256: raise ValueError('digest_mismatch')
            payload=json.loads(raw, object_pairs_hook=_reject_duplicate_json_keys)
            if not isinstance(payload,list) or not 1<=len(payload)<=MAX_RAW_BATCH_RECORDS: raise ValueError('invalid_batch_size')
            records=[Record.model_validate(row) for row in payload]
            identities=[(row.typeID,row.id,row.part) for row in records]
            if len(set(identities))!=len(identities): raise ValueError('duplicate_batch_identity')
        except (ValueError,TypeError,ValidationError,UnicodeError):
            # Never echo Pydantic's input or sample values into errors/logs.
            raise HTTPException(422,'invalid_raw_batch') from None
        with store._lock:
            with store.connection:
                old=store.connection.execute('SELECT hash,ack_json FROM healthkit_raw_batches WHERE request=?',(request_id,)).fetchone()
                if old:
                    if old[0]!=envelope.payload_sha256: raise HTTPException(409,'request_id_reused')
                    return json.loads(old[1])
                before = {}
                if on_commit is not None:
                    try:
                        before = {key: _visible_body(store.connection, key)
                                  for key in {(r.typeID, r.id) for r in records if r.typeID in commit_types}}
                    except Exception as exc:
                        logging.getLogger(__name__).warning('HealthKit energy snapshot lookup failed: %s', type(exc).__name__)
                # L0 raw layer: keep the exact payload bytes before any row is written.
                # If that fails the client gets 503 and retries the same bytes; no ACK without the raw copy.
                archive=RawArchive.from_environment()
                if archive is not None:
                    try:
                        archive.store_healthkit_batch(raw,request_id=request_id,records=len(records))
                    except Exception:
                        raise HTTPException(503,'raw_archive_unavailable') from None
                for row in records:
                    if row.deleted:
                        store.connection.execute('INSERT OR IGNORE INTO healthkit_raw_tombstones(type,uuid) VALUES(?,?)',(row.typeID,row.id))
                for row,body in zip(records,payload):
                    tombstone=store.connection.execute('SELECT 1 FROM healthkit_raw_tombstones WHERE type=? AND uuid=?',(row.typeID,row.id)).fetchone()
                    if tombstone and not row.deleted: continue
                    stored_body = dict(body)
                    stored_body['id'] = row.id
                    encoded=json.dumps(stored_body,sort_keys=True,separators=(',',':'),allow_nan=False)
                    digest=hashlib.sha256(encoded.encode()).hexdigest()
                    previous=store.connection.execute('SELECT hash,expected FROM healthkit_raw_samples WHERE type=? AND uuid=? AND part=? AND snapshot=?',(row.typeID,row.id,row.part,row.snapshotHash)).fetchone()
                    if previous and (previous[0]!=digest or previous[1]!=row.snapshotParts): raise HTTPException(409,'snapshot_part_conflict')
                    inconsistent=store.connection.execute('SELECT 1 FROM healthkit_raw_samples WHERE type=? AND uuid=? AND snapshot=? AND expected!=?',(row.typeID,row.id,row.snapshotHash,row.snapshotParts)).fetchone()
                    if inconsistent: raise HTTPException(409,'snapshot_manifest_conflict')
                    store.connection.execute('INSERT OR IGNORE INTO healthkit_raw_samples(type,uuid,part,hash,snapshot,expected,body_json) VALUES(?,?,?,?,?,?,?)',
                                                          (row.typeID,row.id,row.part,hashlib.sha256(encoded.encode()).hexdigest(),row.snapshotHash,row.snapshotParts,encoded))
                ack={'request_id':request_id,'payload_sha256':envelope.payload_sha256,'received':len(records),'committed':True}
                store.connection.execute('INSERT INTO healthkit_raw_batches(request,hash,ack_json) VALUES(?,?,?)',(request_id,envelope.payload_sha256,json.dumps(ack)))
                if on_commit is not None and before:
                    store.connection.execute('SAVEPOINT energy_journal')
                    try:
                        changed = []
                        for key, previous in before.items():
                            current = _visible_body(store.connection, key)
                            if current != previous:
                                changed.extend(json.loads(b) for b in (previous, current) if b is not None)
                        if changed:
                            on_commit(store.connection, changed)
                    except Exception as exc:
                        store.connection.execute('ROLLBACK TO energy_journal')
                        logging.getLogger(__name__).warning('HealthKit energy journal failed: %s', type(exc).__name__)
                    finally:
                        store.connection.execute('RELEASE energy_journal')
            # Return only after the SQLite transaction commits (including durable ACK).
            return ack

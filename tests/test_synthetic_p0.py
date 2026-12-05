"""One in-process journey with generated samples and a disposable SQLite file."""
from __future__ import annotations

import base64
from contextlib import closing
from datetime import datetime, timedelta, timezone
import hashlib
import json
import sqlite3
from uuid import UUID

import pytest
from fastapi.testclient import TestClient

from synthetic_p0.app import create_candidate

RAW = '/api/v1/healthkit/raw-batches'
ROBUST = '/v2/analytics/robust_baseline'
STORED = '?input=outbox'
TOKEN = 'test-only-phh-synthetic'
AUTH = {'X-HealthKit-Token': TOKEN}
REQUEST = '00000000-0000-0000-0000-000000000ABC'
ANCHOR = datetime(2026, 11, 1, 22, tzinfo=timezone.utc)
BUNDLE = 'example.invalid.phh.synthetic.night-rest'
TYPE = 'HKQuantityTypeIdentifierHeartRateVariabilitySDNN'


@pytest.fixture
def context():
    with create_candidate(expected_token=TOKEN) as app, TestClient(app) as client:
        yield client, app.state.healthkit_store.path


def record(offset, value, *, sample_id=None, start=None):
    timestamp = (ANCHOR + timedelta(days=offset, hours=-10)).timestamp() if start is None else start
    uid = sample_id or str(UUID(int=200 + offset)).upper()
    return {
        'schemaVersion': 1, 'id': uid, 'typeID': TYPE, 'kind': 'quantity',
        'part': 0, 'recordVersion': 1, 'snapshotHash': hashlib.sha256(uid.encode()).hexdigest(),
        'snapshotParts': 1, 'start': timestamp, 'end': timestamp + 1,
        'value': value, 'canonicalUnit': 'ms', 'deleted': False, 'privateLocation': False,
        'source': {'bundle': BUNDLE, 'name': 'Generated example', 'osVersion': 'synthetic'},
    }


def envelope(records, request_id=REQUEST, **overrides):
    payload = records if isinstance(records, bytes) else json.dumps(records, separators=(',', ':')).encode()
    return {
        'schema_version': 1, 'request_id': request_id, 'payload_sha256': hashlib.sha256(payload).hexdigest(),
        'payload_base64': base64.b64encode(payload).decode('ascii'), **overrides,
    }


def post(client, body, request_id=REQUEST, *, authorized=True):
    headers = {'X-Request-ID': request_id, 'Content-Type': 'application/json'}
    if authorized:
        headers.update(AUTH)
    return client.post(RAW, headers=headers, content=body if isinstance(body, bytes) else json.dumps(body))


def state(path):
    # Separate file reader proves commit visibility, not same-connection state.
    with closing(sqlite3.connect(path.as_uri() + '?mode=ro', uri=True)) as db:
        return tuple(db.execute(sql).fetchall() for sql in (
            'SELECT request, hash, ack_json FROM healthkit_raw_batches ORDER BY request',
            'SELECT type, uuid, part, hash, snapshot, expected, body_json FROM healthkit_raw_samples ORDER BY rowid',
            'SELECT type, uuid FROM healthkit_raw_tombstones ORDER BY type, uuid',
        ))


def batch():
    return [record(i, 50 + i % 3) for i in range(-28, -7)] + [record(0, 60)]


def test_outbox_commits_replays_and_drives_the_v2_read_on_the_same_app(context):
    client, path = context
    body = envelope(batch())
    unauthenticated = post(client, body, authorized=False)
    assert unauthenticated.status_code == 401 and unauthenticated.json() == {'detail': 'unauthorized'}
    assert client.get(ROBUST + STORED).status_code == 401
    assert state(path) == ([], [], [])
    empty = client.get(ROBUST + STORED, headers=AUTH).json()
    assert empty['status'] == 'unavailable' and empty['score'] is None

    result = post(client, body)
    assert result.status_code == 200
    ack = {'request_id': REQUEST.lower(), 'payload_sha256': body['payload_sha256'], 'received': 22, 'committed': True}
    assert result.json() == ack
    committed = state(path)
    assert tuple(map(len, committed)) == (1, 22, 0)
    assert json.loads(committed[0][0][2]) == ack
    assert all(row[1] == row[1].lower() for row in committed[1])
    replay = post(client, {**body, 'request_id': REQUEST.lower()}, REQUEST.lower())
    assert replay.status_code == 200 and replay.json() == ack
    assert state(path) == committed

    robust = client.get(ROBUST + STORED, headers=AUTH)
    assert robust.status_code == 200
    assert robust.headers['X-PHH-Analytics-Input'] == 'synthetic_outbox'
    result = robust.json()
    assert result['status'] == 'available' and result['baseline']['days'] == 21
    assert result['data_mode'] == 'synthetic_only' and result['score'] > 50
    assert result['metric_identity'] == {'metric': 'SDNN', 'source': 'apple_healthkit', 'measurement_context': 'night_rest', 'unit': 'ms'}
    # A newer complete snapshot of the same UUID changes the computed result.
    revised = {**batch()[-1], 'value': 43, 'snapshotHash': '2' * 64}
    other = str(UUID(int=42))
    assert post(client, envelope([revised], other), other).status_code == 200
    changed = client.get(ROBUST + STORED, headers=AUTH).json()
    assert changed['status'] == 'available' and changed['score'] < 50
    assert changed['baseline'] == result['baseline']
    before_reads = state(path)
    for endpoint in ('trends', 'recovery', 'readiness'):
        response = client.get(f'/v1/analytics/{endpoint}', headers=AUTH)
        assert response.status_code == 200
        assert response.headers['X-PHH-Analytics-Input'] == 'synthetic_fixture'
        assert response.json()['data_mode'] == 'synthetic_only'
        assert response.json()['contract_version'] == 'ios-analytics-contract-v1'
    assert state(path) == before_reads


@pytest.mark.parametrize('case', ['duplicate_envelope', 'duplicate_payload', 'hash_tamper', 'unknown_version', 'wrong_unit'])
def test_invalid_outbox_rejected_without_writes(context, case):
    client, path = context
    item = record(0, 60)
    body = envelope([item])
    if case == 'duplicate_envelope':
        body = json.dumps(body).replace('"schema_version": 1', '"schema_version": 1, "schema_version": 1').encode()
    elif case == 'duplicate_payload':
        payload = json.dumps([{**item, 'metadata': {'HKTimeZone': 'UTC'}}])
        body = envelope(payload.replace('"HKTimeZone": "UTC"', r'"HKTimeZone": "UTC", "\u0048KTimeZone": "UTC"').encode())
    elif case == 'hash_tamper':
        body['payload_sha256'] = '0' * 64
    elif case == 'unknown_version':
        body['schema_version'] = 2
    elif case == 'wrong_unit':
        body = envelope([{**item, 'canonicalUnit': 's'}])
    before = state(path)
    result = post(client, body)
    assert result.status_code == 422 and result.json() == {'detail': 'invalid_raw_batch'}
    assert state(path) == before == ([], [], [])


def test_hash_bound_replay_conflict_returns_409_without_writes(context):
    client, path = context
    assert post(client, envelope(batch())).status_code == 200
    before = state(path)
    result = post(client, envelope([record(0, 72)]))
    assert result.status_code == 409 and result.json() == {'detail': 'request_id_reused'}
    assert state(path) == before


@pytest.mark.parametrize('suffix, expected', [
    (ROBUST + STORED + '&metric=garmin_rmssd', 400),
    (ROBUST + STORED + '&source=garmin_connect', 400),
    (ROBUST + STORED + '&measurement_context=spot_check', 400),
    (ROBUST + STORED + '&fixture=complete', 400),
    (ROBUST + STORED + '&input=outbox', 400),
    ('/v3/analytics/robust_baseline', 404),
    ('/v1/analytics/robust_baseline', 404),
])
def test_no_identity_or_version_fallback_and_no_writes(context, suffix, expected):
    client, path = context
    assert post(client, envelope(batch())).status_code == 200
    before = state(path)
    assert client.get(suffix, headers=AUTH).status_code == expected
    assert state(path) == before


def test_stale_outbox_data_is_not_upgraded_by_a_wrong_source_or_future_sample(context):
    client, path = context
    stale = batch()[:-1]
    fake_current = {**record(0, 99), 'source': {'bundle': 'example.invalid.other', 'name': 'Other', 'osVersion': 'synthetic'}}
    assert post(client, envelope(stale + [fake_current])).status_code == 200
    before = state(path)
    result = client.get(ROBUST + STORED, headers=AUTH).json()
    assert result['status'] == 'unavailable'
    assert result['latest_observation_age_days'] == 8
    assert 'stale_current_timestamp' in result['quality']
    assert result['score'] is result['anomaly'] is result['trend'] is None
    assert result['current_coverage'] == 0 and result['confidence'] == {'score': 0.0, 'label': 'low'}
    assert state(path) == before
    later = str(UUID(int=42))
    future = record(1, 99, start=ANCHOR.timestamp() + 60)
    assert post(client, envelope([future], later), later).status_code == 200
    result = client.get(ROBUST + STORED, headers=AUTH).json()
    assert result['score'] is None and result['latest_observation_age_days'] == 8
    assert 'future_timestamp' in result['quality']


def test_incomplete_revisions_do_not_replace_committed_snapshot_and_tombstones_do(context):
    client, path = context
    entries = batch()
    assert post(client, envelope(entries)).status_code == 200
    accepted = client.get(ROBUST + STORED, headers=AUTH).json()
    assert accepted['status'] == 'available'
    partial = {**entries[-1], 'value': 36, 'snapshotHash': '3' * 64, 'snapshotParts': 2}
    other_id = str(UUID(int=43))
    assert post(client, envelope([partial], other_id), other_id).status_code == 200
    assert client.get(ROBUST + STORED, headers=AUTH).json() == accepted
    deleted = {**entries[-1], 'part': -1, 'deleted': True}
    delete_id = str(UUID(int=44))
    assert post(client, envelope([deleted], delete_id), delete_id).status_code == 200
    assert len(state(path)[2]) == 1
    after = client.get(ROBUST + STORED, headers=AUTH).json()
    assert after['status'] == 'unavailable' and after['baseline'] == accepted['baseline']


def test_candidate_owns_and_removes_its_database():
    with create_candidate(expected_token=TOKEN) as app:
        path = app.state.healthkit_store.path
        assert path.is_file()
    assert not path.parent.exists()

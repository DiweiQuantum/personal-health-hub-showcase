import sqlite3
import threading
import time
from datetime import date, datetime

from fastapi.testclient import TestClient

from app.hubanalytics import energy, energy_refresh
from app.hubanalytics.energy_refresh import EnergyRefreshWorker, affected_dates, sync_status
from app.main import create_app
from test_energy_routes_integration import fixture_data
from test_raw_batch_limit_500 import TOKEN, post, record


def test_affected_dates_covers_midnight_and_replacement_inputs():
    body = {"typeID": energy.HK_SLEEP, "start": 1767454200.0, "end": 1767540600.0}
    days = affected_dates(body)
    assert date(2026, 1, 3) in days and date(2026, 1, 4) in days


def test_refresh_coalesces_without_reentry_and_recovers_failure(tmp_path):
    path = tmp_path / "refresh.sqlite3"
    calls = []
    lock = threading.Lock()
    active = 0
    maximum = 0

    def compute(_connection, start, end):
        nonlocal active, maximum
        with lock:
            active += 1
            maximum = max(maximum, active)
            calls.append((start, end))
        time.sleep(0.02)
        with lock:
            active -= 1
        if start == date(2026, 1, 4):
            raise RuntimeError("synthetic failure")

    worker = EnergyRefreshWorker(path, coalesce_seconds=60, compute=compute)
    assert worker.enqueue([date(2026, 1, 3)], now=100) == 1
    assert worker.enqueue([date(2026, 1, 3)], now=101) == 1
    with sqlite3.connect(path) as db:
        row = db.execute("SELECT available_at FROM energy_refresh_jobs WHERE date_local='2026-01-03'").fetchone()
        assert row[0] == 160
    assert worker.run_once(now=159) is False
    assert worker.run_once(now=160) is True

    worker.enqueue([date(2026, 1, 4)], now=200)
    assert worker.run_once(now=260) is False  # fixed coalescing deadline is 260
    assert worker.run_once(now=261) is False
    with sqlite3.connect(path) as db:
        assert db.execute("SELECT status FROM energy_refresh_jobs WHERE date_local='2026-01-04'").fetchone()[0] == "failed"
    assert maximum == 1
    assert len(calls) == 2


def test_failed_worker_does_not_publish_revision(tmp_path):
    path = tmp_path / "failed.sqlite3"
    worker = EnergyRefreshWorker(path, compute=lambda *_: (_ for _ in ()).throw(RuntimeError("no")))
    worker.enqueue([date(2026, 1, 5)], now=0)
    assert worker.run_once(now=60) is False
    with sqlite3.connect(path) as db:
        assert sync_status(db, date(2026, 1, 5)) == {'revision': None, 'pending': False}
        assert db.execute("SELECT status FROM energy_refresh_jobs").fetchone()[0] == "failed"


def test_recover_claim_and_keep_upload_during_compute(tmp_path):
    path = tmp_path / 'recovery.sqlite3'
    day = date(2026, 1, 3)
    worker = EnergyRefreshWorker(path)
    worker.enqueue([day], now=0)
    with sqlite3.connect(path) as db:
        db.execute("UPDATE energy_refresh_jobs SET status='running'")
    calls = []

    def compute(_db, start, end):
        assert start == end == day
        assert worker.run_once(now=60) is False  # different instance can't reenter
        if not calls:
            worker.enqueue([day], now=65)
        calls.append(start)

    restarted = EnergyRefreshWorker(path, compute=compute)
    assert restarted.run_once(now=60)
    assert restarted.run_once(now=124) is False
    assert restarted.run_once(now=125)
    assert calls == [day, day]


def test_raw_ack_coalesces_and_preserves_snapshot_on_worker_failure(tmp_path, monkeypatch, caplog):
    monkeypatch.setenv('HEALTHKIT_INGESTION_TOKEN', TOKEN)
    app = create_app(tmp_path / 'synthetic.sqlite3', enable_raw=True, read_token='fixture-read')
    worker = app.state.energy_worker
    db = app.state.database.connection
    fixture_data(db)
    monkeypatch.setattr(energy_refresh, 'time', type('Clock', (), {'time': staticmethod(lambda: 100), 'perf_counter': staticmethod(time.perf_counter)}))
    day = '2026-01-03'
    sync_url = f'/api/analytics/energy/sync?date={day}'
    energy_url = f'/api/analytics/energy?date={day}'
    auth = {'Authorization': 'Bearer fixture-read'}
    base = datetime.fromisoformat(day + 'T03:31:42+08:00').timestamp()
    first = dict(record(1), typeID=energy.HK_SLEEP, kind='category', value=None, canonicalUnit=None,
                 start=base - 3600, end=base, categoryValue=3)
    second = dict(first, **{k: record(2)[k] for k in ('id', 'snapshotHash')}, start=base, end=base + 433)
    with TestClient(app) as client:
        assert client.get(sync_url).status_code == 401
        assert client.get('/app/').status_code == 200
        for sample in (first, second):
            response, _, _ = post(client, [sample])
            assert response.status_code == 200 and response.json()['committed'] is True
        assert client.get(sync_url, headers=auth).json() == {'revision': None, 'pending': True}
        assert worker.run_once(now=159) is False
        started = time.perf_counter()
        assert worker.run_once(now=160) is True
        print(f'Synthetic upload-to-energy worker (one date, two batches): {(time.perf_counter()-started)*1000:.2f} ms')
        assert worker.run_once(now=160) is False
        snapshot = client.get(energy_url, headers=auth).json()
        assert energy._epoch(snapshot['as_of']) == base + 433
        assert snapshot['revision']
        assert client.get(sync_url, headers=auth).json() == {'revision': snapshot['revision'], 'pending': False}
        assert db.execute('SELECT date_local FROM derived_daily_energy').fetchall()[0][0] == day
        assert post(client, [second])[0].status_code == 200
        assert not client.get(sync_url, headers=auth).json()['pending']
        tombstone = dict(second, deleted=True, start=None, end=None, categoryValue=None, part=-1)
        assert post(client, [tombstone])[0].json()['committed'] is True
        assert client.get(sync_url, headers=auth).json()['pending']

        def fail(*_):
            raise RuntimeError('do not log values')

        monkeypatch.setattr(worker, '_compute', fail)
        assert worker.run_once(now=160) is False
        assert 'HealthKit energy refresh failed: RuntimeError' in caplog.text
        assert 'do not log values' not in caplog.text
        assert client.get(energy_url, headers=auth).json() == snapshot
        assert db.execute('SELECT count(*) FROM healthkit_raw_batches').fetchone()[0] == 4


def test_upload_starts_lifespan_worker_without_manual_recompute(tmp_path, monkeypatch):
    monkeypatch.setenv('HEALTHKIT_INGESTION_TOKEN', TOKEN)
    app = create_app(tmp_path / 'background.sqlite3', enable_raw=True, read_token='fixture-read')
    app.state.energy_worker.coalesce_seconds = 0
    sample = dict(record(3), typeID=energy.HK_HR, value=60.0, canonicalUnit='count/min')
    with TestClient(app) as client:
        response, _, _ = post(client, [sample])
        assert response.status_code == 200 and response.json()['committed']
        day = next(iter(affected_dates(sample))).isoformat()
        url = f'/api/analytics/energy/sync?date={day}'
        deadline = time.monotonic() + 4
        while time.monotonic() < deadline:
            status = client.get(url, headers={'Authorization': 'Bearer fixture-read'}).json()
            if status['revision'] and not status['pending']:
                break
            time.sleep(.05)
        else:
            raise AssertionError('committed raw batch did not publish energy asynchronously')

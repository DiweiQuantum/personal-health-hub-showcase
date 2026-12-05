import json
import sqlite3
import subprocess
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from app.main import create_app
from app.checkin import initialize, today_hkt
from app.calibration import calibration_report, spearman
from app.hubanalytics.scores import DDL


def test_auth_validation_and_upsert(tmp_path, monkeypatch):
    monkeypatch.setenv('HEALTHKIT_INGESTION_TOKEN', 'fixture-ingest')
    client = TestClient(create_app(tmp_path / 'db', enable_raw=True, read_token='test'))
    day = today_hkt().isoformat()
    url = '/api/checkin'
    put = f'{url}/{day}'
    auth = {'Authorization': 'Bearer test'}
    assert client.put(put, json={'feel': 3}).status_code == 401
    assert client.get(url).status_code == 401
    assert client.put(put, headers={'X-HealthKit-Token': 'fixture-ingest'}, json={'feel': 3}).status_code == 401
    assert client.get('/api/v1/healthkit/status', headers={'X-HealthKit-Token': 'test'}).status_code == 401
    assert client.post('/api/checkins', headers=auth, json={'feel': 3}).status_code == 404
    for feel in [True, 0, 6, 3.0, '3', None]:
        assert client.put(put, headers=auth, json={'feel': feel}).status_code == 422
    for bad in ['20260101', '2026-1-01', '2026-02-30', '2026-W01-1']:
        assert client.put(f'{url}/{bad}', headers=auth, json={'feel': 3}).status_code == 422
    for invalid in [{'date_local': day}, {'note': 'x'*501}, {'note': 5}]:
        assert client.put(put, headers=auth, json={'feel': 3, **invalid}).status_code == 422
    assert client.put(put, headers=auth, json={}).status_code == 422
    first = client.put(put, headers=auth, json={'feel': 3, 'note': '你'*500}).json()
    con = client.app.state.database.connection
    con.execute("UPDATE subjective_checkin SET updated_at='2000-01-01 00:00:00'")
    con.commit()
    second = client.put(put, headers=auth, json={'feel': 4}).json()
    assert second['note'] == '你'*500 and second['created_at'] == first['created_at']
    assert second['updated_at'] != '2000-01-01 00:00:00'
    assert client.put(put, headers=auth, json={'feel': 5, 'note': None}).json()['note'] is None
    got = client.get(url+'?days=1', headers=auth).json()
    assert got['today'] == day and len(got['items']) == 1 and got['items'][0]['feel'] == 5
    for days in (0, 366, 'x'):
        assert client.get(f'{url}?days={days}', headers=auth).status_code == 422
    assert client.get(url+'?days=365', headers=auth).status_code == 200
    client.app.state.database.close()
    restarted = TestClient(create_app(tmp_path / 'db', read_token='test'))
    assert restarted.get(url+'?days=1', headers=auth).json()['items'][0]['feel'] == 5
    restarted.app.state.database.close()


def test_additive_schema_is_idempotent_and_constrained():
    con = sqlite3.connect(':memory:')
    con.execute('CREATE TABLE daily_checkins(date_local TEXT, feel INTEGER)')
    con.execute("INSERT INTO daily_checkins VALUES ('2026-01-01', 3)")
    initialize(con)
    con.execute("INSERT INTO subjective_checkin(date_local, feel) VALUES ('2026-01-01', 2)")
    initialize(con)
    assert con.execute('SELECT feel FROM daily_checkins').fetchall() == [(3,)]
    assert con.execute('SELECT feel FROM subjective_checkin').fetchall() == [(2,)]
    for bad_date, bad_feel in [(None, 2), ('2026-01-01', 1), ('2026-01-02', None), ('2026-01-02', 6), ('2026-01-02', 1.5)]:
        with pytest.raises(sqlite3.IntegrityError):
            con.execute('INSERT INTO subjective_checkin(date_local, feel) VALUES (?, ?)', (bad_date, bad_feel))


def test_access_verifier(tmp_path):
    class Verifier:
        def verify(self, token):
            from app.access_auth import AccessDenied
            if token != 'user':
                raise AccessDenied('invalid')
    client = TestClient(create_app(tmp_path/'db', read_token='test', access_verifier=Verifier()))
    url = f'/api/checkin/{today_hkt().isoformat()}'
    for token, status in [('bad', 401), ('user', 200)]:
        headers = {'Cf-Access-Jwt-Assertion': token}
        assert client.put(url, json={'feel': 1}, headers=headers).status_code == status
        assert client.get('/api/checkin', headers=headers).status_code == status
        assert client.get('/api/analytics/calibration', headers=headers).status_code == status


def test_put_and_calibration_routes_at_hkt_midnight(tmp_path, monkeypatch):
    class Clock:
        @staticmethod
        def now(tz):
            return datetime(2026, 11, 24, 16, 1, tzinfo=timezone.utc).astimezone(tz)

    monkeypatch.setattr('app.checkin.datetime', Clock)
    client = TestClient(create_app(tmp_path/'db', read_token='test'))
    auth = {'Authorization': 'Bearer test'}
    checkins = '/api/checkin'
    cal = '/api/analytics/calibration'
    day = '2026-11-25'
    put = f'{checkins}/{day}'
    payload = {'feel': 4, 'note': 'note'}
    assert client.put(put, json=payload).status_code == 401
    assert client.get(cal).status_code == 401
    first = client.put(put, json=payload, headers=auth).json()
    assert client.put(put, json={'feel': 2}, headers=auth).json()['note'] == 'note'
    for date_local in ('2026-11-26', '2026-10-26', '2026-10-27', '2026-11-24'):
        assert client.put(f'{checkins}/{date_local}', json=payload, headers=auth).status_code == 200
    got = client.get(checkins+'?days=1', headers=auth).json()
    assert got['today'] == day and len(got['items']) == 1
    assert got['items'][0]['feel'] == 2 and got['items'][0]['created_at'] == first['created_at']
    assert [r['date_local'] for r in client.get(checkins, headers=auth).json()['items']] == ['2026-10-27', '2026-11-24', day]
    assert client.get(cal+'?days=0', headers=auth).status_code == 422
    assert client.get(cal+'?days=366', headers=auth).status_code == 422
    got = client.get(cal+'?days=1', headers=auth).json()
    assert got['through'] == day and got['checkin_days'] == 1 and got['status'] == '不足以校准'
    disabled = TestClient(create_app(tmp_path/'disabled', read_token=''))
    assert disabled.put(put, json=payload).status_code == 503
    assert disabled.get(checkins).status_code == 503
    assert disabled.get(cal).status_code == 503


def test_pairs_gaps_threshold_constant_and_cli(tmp_path):
    db = tmp_path/'db.sqlite'
    con = sqlite3.connect(db)
    initialize(con)
    today = today_hkt()
    for i in range(21):
        con.execute('insert into subjective_checkin(date_local,feel) values(?,?)', ((today-timedelta(days=i)).isoformat(), i%5+1))
    con.commit()
    absent = calibration_report(con, today)
    assert not absent['score_table_available'] and absent['metrics']['recovery']['0']['rho'] is None
    assert absent['status'] == '不足以校准'
    con.execute(DDL.replace('derived_scores(', 'derived_scores_v2('))
    for i in range(22):
        day = (today-timedelta(days=i)).isoformat()
        if i == 5: continue
        for metric, val in [('recovery', i%5+1), ('sleep', 1)]:
            con.execute('insert into derived_scores_v2 values(?,?,?,?,?,?,?,?,?,?)', (day,metric,val,1,'[]','[]',None,'daily-scores-v2','custom_unvalidated','now'))
    con.commit()
    report = calibration_report(con, today)
    assert report['status'] == '不足以校准'
    assert report['metrics']['recovery']['0']['n'] == 20
    assert report['metrics']['recovery']['0']['rho'] is None
    assert report['metrics']['recovery']['1']['n'] == 20
    assert report['metrics']['sleep']['0']['rho'] is None
    day = (today-timedelta(days=5)).isoformat()
    con.execute('insert into derived_scores_v2 values(?,?,?,?,?,?,?,?,?,?)', (day,'recovery',1,1,'[]','[]',None,'daily-scores-v2','custom_unvalidated','now'))
    con.commit()
    report = calibration_report(con, today)
    assert report['status'] == '未验证'
    assert report['metrics']['recovery']['0']['n'] == 21
    assert report['metrics']['recovery']['0']['rho'] == 1
    assert len(report['metrics']['recovery']['0']['ci95']) == 2
    assert spearman([1,1,2], [1,1,2]) == 1
    assert spearman([1,1,1], [1,2,3]) is None
    assert report == calibration_report(con, today)
    cli = Path(__file__).resolve().parents[1]/'scripts/calibration_report.py'
    original = db.read_bytes()
    got = subprocess.check_output([sys.executable, str(cli), '--db', str(db)], text=True)
    assert json.loads(got) == report
    assert db.read_bytes() == original


def test_exact_calendar_lag_and_version():
    con = sqlite3.connect(':memory:')
    initialize(con)
    con.execute(DDL.replace('derived_scores(', 'derived_scores_v2('))
    today = today_hkt()
    con.execute('insert into subjective_checkin(date_local,feel) values(?,?)', (today.isoformat(), 3))
    def add(day, version):
        con.execute('insert into derived_scores_v2 values(?,?,?,?,?,?,?,?,?,?)',
                    (day.isoformat(), 'recovery', 42, 1, '[]', '[]', None, version, 'custom_unvalidated', 'now'))
    add(today - timedelta(days=2), 'daily-scores-v2')
    add(today - timedelta(days=1), 'daily-scores-v1')
    report = calibration_report(con, today)
    assert report['status'] == '不足以校准'
    assert report['metrics']['recovery']['0']['n'] == 0
    assert report['metrics']['recovery']['1']['n'] == 0
    con.execute('delete from derived_scores_v2 where date_local=?', ((today-timedelta(days=1)).isoformat(),))
    add(today - timedelta(days=1), 'daily-scores-v2')
    report = calibration_report(con, today)
    assert report['metrics']['recovery']['0']['n'] == 0
    assert report['metrics']['recovery']['1']['n'] == 1

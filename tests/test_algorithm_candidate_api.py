from datetime import date, timedelta
import hmac
import json
import sqlite3

from fastapi import Depends, FastAPI, Header, HTTPException
from fastapi.testclient import TestClient

from app.candidate_routes import register_candidate_routes
from app.db import Database
from app.hubanalytics import jobs, l2
from app.hubanalytics.load import fit_trimp_to_tss
from app.hubanalytics.weekly_load import build_consistency, build_multisport, p3_week_targets
from app.main import create_app


def _auth_dependencies():
    def read_auth(authorization: str | None = Header(default=None)) -> None:
        scheme, _, token = (authorization or '').partition(' ')
        if scheme.lower() != 'bearer' or not hmac.compare_digest(token, 'synthetic'):
            raise HTTPException(401, 'unauthorized')

    def write_auth(x_phh_zone_confirmation: str | None = Header(default=None)) -> None:
        if not hmac.compare_digest(x_phh_zone_confirmation or '', 'synthetic-write'):
            raise HTTPException(403, 'zone_confirmation_requires_write_permission')

    return [Depends(read_auth)], [Depends(write_auth)]


def test_staging_candidate_routes_auth_and_rollback(tmp_path, monkeypatch):
    monkeypatch.setenv('PERSONAL_HEALTH_HUB_ENABLE_ANALYTICS_CANDIDATES', '1')
    db = Database(tmp_path / 'candidate.db')
    db.initialize()
    c = db.connection
    jobs.ensure_tables(c)
    l2.ensure_tables(c)
    l2.build_candidate_daily(c, date(2026, 1, 1), 'now')
    from app.hubanalytics.durability import rebuild_durability
    rebuild_durability(c, [], date(2026, 1, 1))
    c.commit()
    read_auth, write_auth = _auth_dependencies()
    routes = ('body-mass', 'durability', 'multisport', 'consistency', 'heart-zones/candidate')
    auth = {'Authorization': 'Bearer synthetic'}

    staging = FastAPI()
    assert register_candidate_routes(staging, c, read_auth, write_auth=write_auth) is True
    with TestClient(staging) as client:
        for route in routes:
            path = '/api/analytics/' + route
            assert client.get(path).status_code == 401
            r = client.get(path, headers=auth)
            assert r.status_code == 200, r.text
            assert r.json()['evidence_level'] == 'custom_unvalidated'
            assert 'no-store' in r.headers['Cache-Control']
        assert client.post('/api/analytics/heart-zones/confirm', json={}).status_code == 401
        assert client.post('/api/analytics/heart-zones/confirm', headers=auth, json={}).status_code == 403
        assert client.post('/api/analytics/heart-zones/confirm', headers={**auth, 'X-PHH-Zone-Confirmation': 'synthetic-write'}, json={}).status_code == 422

    rollback = FastAPI()
    monkeypatch.delenv('PERSONAL_HEALTH_HUB_ENABLE_ANALYTICS_CANDIDATES')
    assert register_candidate_routes(rollback, c, read_auth, write_auth=write_auth) is False
    with TestClient(rollback) as client:
        assert client.get('/api/analytics/consistency', headers=auth).status_code == 404


def test_candidate_registrar_requires_explicit_write_auth(tmp_path):
    app = FastAPI()
    connection = sqlite3.connect(tmp_path / 'empty.db')
    read_auth, _ = _auth_dependencies()
    try:
        register_candidate_routes(app, connection, read_auth, write_auth=[])
    except ValueError as exc:
        assert str(exc) == 'candidate_write_authentication_required'
    else:
        raise AssertionError('missing write auth was accepted')


def test_complete_weeks_targets_and_partial_tss(tmp_path):
    app = create_app(tmp_path/'weekly.db', read_token='synthetic')
    c = app.state.database.connection
    jobs.ensure_tables(c)
    l2.ensure_tables(c)
    today = date(2026, 1, 5)
    start = today - timedelta(weeks=20)
    for i in range(140):
        d = str(start+timedelta(days=i))
        c.execute('INSERT INTO derived_daily_load VALUES(?,?,?,?,?,?,?,?,?,?)', (d, int(i<133), int(i<133), 10 if i<133 else 0, 0,0,0,'v','h','t'))
    week = today-timedelta(weeks=2)
    c.execute('CREATE TABLE training_plan_state(id INTEGER PRIMARY KEY, summary_json TEXT NOT NULL)')
    plan = {'today':str(week),'weeks':[{'week_start':str(week),'target_trimp':100}]}
    c.execute('INSERT INTO training_plan_state VALUES(1,?)', (json.dumps(plan),))
    r=build_consistency(c,today,p3_week_targets(c))
    assert r['weeks'][-2]['target_source']=='p3' and r['weeks'][-2]['met'] is False
    assert r['gap_weeks']==1 and r['streak']==0
    assert p3_week_targets(c, history=plan) == p3_week_targets(c)
    later = {'today': str(week + timedelta(weeks=1)), 'weeks': [{'week_start': str(week), 'target_trimp': 999}]}
    assert p3_week_targets(c, history=[later, plan]) == {week: 100}
    c.execute('INSERT INTO derived_daily_load_candidate VALUES(?,?,?,?,?,?,?,?,?,?,?,?)',(str(week),1,None,None,0,json.dumps({'run':{'sessions':1,'tss_points':None,'unscored_sessions':1}}),None,None,None,0,'v','t'))
    sport=build_multisport(c,today,include_threshold=False)['weeks'][-2]['sports']['run']
    assert sport=={'sessions':1,'tss_points':None,'unscored_sessions':1}
    good=fit_trimp_to_tss((i,1.25*i) for i in range(1,40))
    assert good['accepted'] and good['r2']==1 and good['slope']==1.25

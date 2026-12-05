"""Optional synthetic P4 smoke. Run with the P1/P2/P3 candidates assembled."""
import json
import os
import socket
import subprocess
import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
import uvicorn
from fastapi import Request
from fastapi.responses import HTMLResponse, JSONResponse
from fastapi.testclient import TestClient

from app.checkin import today_hkt
from app.hubanalytics import energy, jobs, l2, scores
from app.hubanalytics.api_routes import register_route_routes
from app.hubanalytics.routes import rebuild_routes
from app.knowledge.brief import build_brief
from app.knowledge.store import ensure_tables as ensure_knowledge_tables
from app.main import create_app

BROWSER_MODULE = os.environ.get("PHH_P4_PLAYWRIGHT")


def seed(db, day):
    ensure_knowledge_tables(db)
    jobs.ensure_tables(db)
    l2.ensure_tables(db)
    energy.ensure_energy_schema(db)
    db.execute(scores.DDL.replace('derived_scores(', 'derived_scores_v2('))
    today = day.isoformat()
    yesterday = (day - timedelta(days=1)).isoformat()
    ts = f'{today}T04:00:00Z'
    with db:
        db.execute("INSERT INTO derived_runs(job, computed_at, params_json, summary_json) VALUES ('l2', ?, ?, '{}')",
                   (ts, json.dumps({'session': {'hr_max': 185}})))
        for local_day in (today, yesterday):
            db.execute('INSERT INTO derived_daily_health(date_local,sessions,trimp,resting_hr,sleep_s,hrv_sdnn_ms,'
                       'sources_json,algorithm_version,params_hash,computed_at) VALUES (?,1,25,61,26400,55,?,?,?,?)',
                       (local_day, '{}', 'synthetic', 'fixture', ts))
            for score, value in (('recovery', 76), ('sleep', 82), ('load', 0)):
                db.execute('INSERT INTO derived_scores_v2 VALUES (?,?,?,?,?,?,?,?,?,?)',
                           (local_day, score, value, 1, '[]', '[]', None, 'daily-scores-v2', 'custom_unvalidated', ts))
        for aid in range(1, 4):
            ride_day = (day - timedelta(days=12 - aid)).isoformat()  # outside the 7-day rollup
            start = f'{ride_day}T01:00:00Z'
            duration = 530 - 30 * aid
            db.execute('INSERT INTO activities(id,source_system,source_record_id,activity_type,start_time_utc,'
                       'duration_s,distance_m,average_hr_bpm) VALUES (?,?,?,?,?,?,?,?)',
                       (aid, 'synthetic', str(aid), 'Ride', start, duration, 1000, 124 - aid))
            db.execute('INSERT INTO derived_session_features(activity_id,date_local,start_time_utc,sport,'
                       'duration_s,distance_m,avg_hr,hr_s,power_s,flags_json,input_fingerprint,algorithm_version,params_hash,computed_at)'
                       " VALUES (?,?,?,'ride',?,1000,?,0,0,'[]','fixture','synthetic','fixture',?)",
                       (aid, ride_day, start, duration, 124 - aid, ts))
            coords = [[0.002 + (i % 20) * .000012, .002 + i * .0001] for i in range(96)]
            for name, values in [('latlng', coords), ('power', list(range(130, 226))),
                                 ('heart_rate', [130] * 96), ('speed', [3 + i / 48 for i in range(96)])]:
                db.execute("INSERT INTO activity_streams(activity_id,stream_name,unit,time_basis,values_json)"
                           " VALUES (?,?,?,'sample_index',?)", (aid, name, 'm/s' if name == 'speed' else 'provider', json.dumps(values)))
        payload = {'date_local': today, 'timezone': energy.DEFAULT_TZ, 'step_min': 15, 'current_value': 57.5, 'revision': 'rev-1',
                   'as_of': datetime.now(timezone.utc).isoformat(), 'coverage': {'ratio': 3 / 96},
                   'series': [{'time': f'{today}T{clock}:00+08:00', 'value': v}
                              for clock, v in [('07:00', 85), ('07:15', 85.2), ('12:00', 57.5)]],
                   'depletion': {'exercise': 28}, 'recharge': {'sleep': 9.5},
                   'events': [{'kind': 'exercise', 'sport': 'ride', 'time': f'{today}T03:30:00Z', 'delta': -28}]}
        db.execute('INSERT INTO derived_daily_energy (date_local,timezone,algorithm_version,payload_json,evidence_level,computed_at)'
                   ' VALUES (?,?,?,?,?,?)', (today, energy.DEFAULT_TZ, energy.ALGORITHM_VERSION, json.dumps(payload), energy.EVIDENCE_LEVEL, ts))
        brief = build_brief(db, day, '仅合成测试')
        db.execute("INSERT INTO ai_reports(report_type,report_date,data_cutoff,evidence_json,uncertainty,content)"
                   " VALUES ('coach_daily',?,?,'{}','synthetic',?)", (today, ts, brief))
    rebuild_routes(db, mask_m=200)
    return yesterday


@pytest.mark.skipif(not BROWSER_MODULE, reason='set PHH_P4_PLAYWRIGHT to a pinned Playwright npm module')
@pytest.mark.parametrize('engine', ['chromium', 'webkit'])
def test_synthetic_phone_layout_matrix(tmp_path, engine):
    key = 'synthetic-p4-read-key'
    day = today_hkt()
    app = create_app(tmp_path / 'synthetic.sqlite3', read_token=key)
    db = app.state.database.connection
    yesterday = seed(db, day)
    auth = next(r.dependencies for r in app.routes if r.path == '/api/activities')
    paths = {r.path for r in app.routes}
    assert '/api/coach/training-advice' in paths, 'assemble P3 before running the browser matrix'
    if '/api/analytics/energy' not in paths:
        energy.register_energy_routes(app, app.state.reader, auth)
    if '/api/activities/{activity_id}/track' not in paths:
        register_route_routes(app, app.state.reader, auth)

    @app.get('/p4-bootstrap')
    def bootstrap():
        return HTMLResponse('<!doctype html><title>Synthetic browser only</title>')

    @app.middleware('http')
    async def synthetic_only(request: Request, call_next):
        if request.cookies.get('phh_fixture') != '1':
            return await call_next(request)
        request.scope['headers'].append((b'authorization', ('Bearer ' + key).encode()))
        variant = request.headers.get('x-phh-matrix')
        path = request.url.path
        if variant == 'fail-write' and request.method == 'PUT':
            return JSONResponse({'detail': 'synthetic_retry'}, status_code=503)
        if variant == 'missing':
            if path == '/api/analytics/scores':
                return JSONResponse({'items': [{'date_local': yesterday, 'recovery': {'value': 76}}]})
            if path == '/api/analytics/energy':
                return JSONResponse({'date_local': day.isoformat(), 'current_value': None, 'series': []})
            if path == '/api/activities/3/track':
                return JSONResponse({'mask_m': 200, 'reason': 'no_visible_track', 'route_id': None, 'segments': []})
        if path == '/api/analytics/energy/sync':
            return JSONResponse({'revision': 'rev-2' if request.cookies.get('phh_energy_refresh') == '1' else 'rev-1', 'pending': False})
        if path == '/api/maps/basemap.pmtiles':
            return JSONResponse({'detail': 'synthetic_no_basemap'}, status_code=404)
        response = await call_next(request)
        if path == '/api/analytics/energy' and request.cookies.get('phh_energy_refresh') == '1':
            data = json.loads(b''.join([chunk async for chunk in response.body_iterator]))
            data.update(revision='rev-2', current_value=73)
            return JSONResponse(data)
        if path == '/api/coach/training-advice' and variant in ('rich', 'rich-zero', 'signed-ctl'):
            # P3 does not yet emit the optional same-unit values and structured workout fields.
            data = json.loads(b''.join([chunk async for chunk in response.body_iterator]))
            data['advice'].update(date=day.isoformat(), duration_min=35, target_zone='Z2 · 120–135 bpm',
                                  unit='TRIMP', weekly_target=100, completed=0 if variant == 'rich-zero' else 42)
            if variant == 'signed-ctl':
                data['advice'].update(unit='ΔCTL', weekly_target=None, completed=-2)
            return JSONResponse(data)
        return response

    with TestClient(app) as client:
        for path in (f'/api/analytics/energy?date={day}', '/api/activities/3/track', '/api/coach/training-advice', '/api/coach/training-settings'):
            assert client.get(path).status_code == 401

    with socket.socket() as sock:
        sock.bind(('127.0.0.1', 0))
        url = f'http://127.0.0.1:{sock.getsockname()[1]}'
        server = uvicorn.Server(uvicorn.Config(app, log_level='error', access_log=False))
        thread = threading.Thread(target=server.run, kwargs={'sockets': [sock]}, daemon=True)
        thread.start()
        try:
            for _ in range(100):
                if server.started:
                    break
                time.sleep(.02)
            assert server.started
            subprocess.run(['node', str(Path(__file__).with_name('p4_browser.cjs')), url, engine], check=True, timeout=100)
        finally:
            server.should_exit = True
            thread.join(timeout=5)
        assert not thread.is_alive()

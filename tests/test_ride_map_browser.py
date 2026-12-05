"""Optional real-browser P2 smoke; only synthetic data, guarded by conftest."""
import json
import os
import re
import socket
import subprocess
import threading
import time
from pathlib import Path

import pytest
import uvicorn
from fastapi import Request
from fastapi.responses import HTMLResponse

from app.hubanalytics.api_routes import register_route_routes
from app.hubanalytics.routes import rebuild_routes
from app.main import create_app

ASSETS = '/app/components/ride-map/'


def test_standalone_map_network_allowlist():
    widget = Path(__file__).parents[1] / 'backend/app/web/components/ride-map/ride-map.js'
    js = widget.read_text()
    assert set(re.findall(r'https?://[^"\s]+', js)) == {
        'http://www.w3.org/2000/svg',  # XML namespace, no request
        'https://cdn.jsdelivr.net/npm/pmtiles@4.3.0/dist/pmtiles.js',
        'https://cdn.jsdelivr.net/npm/maplibre-gl@4.7.1/dist/maplibre-gl.js',
        'https://cdn.jsdelivr.net/npm/maplibre-gl@4.7.1/dist/maplibre-gl.css',
        'https://www.openstreetmap.org/copyright', 'https://protomaps.com/',  # link only
    }
    assert len(re.findall(r'sha384-[A-Za-z0-9+/]{64}', js)) == 3
    assert 'redirect:"error"' in js and 'cache:"no-store"' in js and 'credentials:"same-origin"' in js


@pytest.mark.skipif(not (os.environ.get('PHH_P2_TEST_MAP_DIR') and os.environ.get('PHH_P2_TEST_PLAYWRIGHT')),
                    reason='requires a local synthetic Protomaps extract and pinned Playwright with Chromium')
def test_real_chromium_synthetic_map_and_fallback(tmp_path):
    key = 'synthetic-only-key-p2'
    app = create_app(tmp_path/'synthetic.sqlite3', read_token=key)
    db = app.state.database.connection
    with db:
        for aid in range(1,4):
            db.execute('INSERT INTO activities(id,source_system,source_record_id,activity_type,start_time_utc,'
                       'duration_s,distance_m,average_hr_bpm) VALUES(?,?,?,?,?,?,?,?)',
                       (aid,'synthetic',str(aid),'Ride',f'2026-01-0{aid}T00:00:00Z', 240-aid, 800, 120+aid))
            coords = [[51.502+i*.00004, -.125+i*.0001] for i in range(96)]
            for name,values in [('latlng',coords), ('power',list(range(130,226))), ('heart_rate',[130]*96)]:
                db.execute("INSERT INTO activity_streams(activity_id,stream_name,unit,time_basis,values_json)"
                           " VALUES(?,?,'provider','sample_index',?)", (aid,name,json.dumps(values)))
    rebuild_routes(db, mask_m=200)
    auth = next(r.dependencies for r in app.routes if r.path == '/api/activities')
    register_route_routes(app,app.state.reader,auth,map_dir=os.environ['PHH_P2_TEST_MAP_DIR'])

    @app.middleware('http')
    async def synthetic_auth_cookie(request: Request, call_next):
        if request.cookies.get('phh_fixture') == '1':
            request.scope['headers'].append((b'authorization', ('Bearer '+key).encode()))
        return await call_next(request)

    @app.get('/smoke')
    def smoke():
        return HTMLResponse(f'''<!doctype html><meta name="viewport" content="width=device-width,initial-scale=1">
<link rel="stylesheet" href="{ASSETS}ride-map.css"><main id="ride"></main>
<script src="{ASSETS}ride-map.js"></script>
<script>PHHRideMap.mount(document.getElementById('ride'), 3);</script>''')

    with socket.socket() as sock:
        sock.bind(('127.0.0.1',0))
        url = f'http://127.0.0.1:{sock.getsockname()[1]}'
        server = uvicorn.Server(uvicorn.Config(app, log_level='error', access_log=False))
        thread = threading.Thread(target=server.run, kwargs={'sockets':[sock]}, daemon=True)
        thread.start()
        try:
            for _ in range(100):
                if server.started:
                    break
                time.sleep(.02)
            assert server.started
            subprocess.run(['node',str(Path(__file__).with_name('ride_map_chromium.cjs')),url],
                           check=True,timeout=60)
        finally:
            server.should_exit=True
            thread.join(timeout=5)
        assert not thread.is_alive()

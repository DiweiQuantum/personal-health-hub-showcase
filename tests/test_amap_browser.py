"""AMap drawing in real browsers against a stand-in for AMap's script; synthetic data, no request leaves the machine."""
import json
import os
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

MODULE = os.environ.get("PHH_P4_PLAYWRIGHT")
ASSETS = "/app/components/ride-map/"
KEY, CODE = "synthetickey0123456789", "syntheticcode9876543210"


@pytest.mark.skipif(not MODULE, reason="set PHH_P4_PLAYWRIGHT to a pinned Playwright npm module")
@pytest.mark.parametrize("engine", ["chromium", "webkit"])
@pytest.mark.parametrize("mode", ["amap", "blocked", "unconfigured"])
def test_amap_base_map_and_fallbacks(tmp_path, monkeypatch, engine, mode):
    monkeypatch.setenv("PERSONAL_HEALTH_HUB_DISABLE_ENERGY_ROUTES", "1")
    if mode != "unconfigured":
        env = tmp_path / "amap.env"
        env.write_text(f"AMAP_JS_KEY={KEY}\nAMAP_SECURITY_JS_CODE={CODE}\n")
        env.chmod(0o600)
        monkeypatch.setenv("PERSONAL_HEALTH_HUB_AMAP_ENV", str(env))
    key = "synthetic-amap-read-key"
    app = create_app(tmp_path / "synthetic.sqlite3", read_token=key)
    db = app.state.database.connection
    with db:
        for aid in range(1, 4):
            db.execute("INSERT INTO activities(id,source_system,source_record_id,activity_type,start_time_utc,"
                       "duration_s,distance_m,average_hr_bpm) VALUES(?,?,?,?,?,?,?,?)",
                       (aid, "synthetic", str(aid), "Ride", f"2026-01-0{aid}T00:00:00Z", 240 - aid, 800, 120 + aid))
            coords = [[22.502 + i * .00004, 114.045 + i * .0001] for i in range(96)]   # synthetic, near the border
            for name, values in [("latlng", coords), ("power", list(range(130, 226))), ("heart_rate", [130] * 96)]:
                db.execute("INSERT INTO activity_streams(activity_id,stream_name,unit,time_basis,values_json)"
                           " VALUES(?,?,'provider','sample_index',?)", (aid, name, json.dumps(values)))
    rebuild_routes(db, mask_m=200)
    auth = next(r.dependencies for r in app.routes if r.path == "/api/activities")
    register_route_routes(app, app.state.reader, auth)

    @app.middleware("http")
    async def synthetic_auth_cookie(request: Request, call_next):
        if request.cookies.get("phh_fixture") == "1":
            request.scope["headers"].append((b"authorization", ("Bearer " + key).encode()))
        return await call_next(request)

    @app.get("/smoke")
    def smoke():
        return HTMLResponse(f'''<!doctype html><meta name="viewport" content="width=device-width,initial-scale=1">
<link rel="stylesheet" href="{ASSETS}ride-map.css"><main><div id="ride"></div><div id="thumb"></div></main>
<script src="{ASSETS}ride-map.js"></script>
<script>PHHRideMap.mount(document.getElementById('ride'), 3, {{history:false}});
PHHRideMap.mount(document.getElementById('thumb'), 2, {{preview:true, history:false}});</script>''')

    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        url = f"http://127.0.0.1:{sock.getsockname()[1]}"
        server = uvicorn.Server(uvicorn.Config(app, log_level="error", access_log=False))
        thread = threading.Thread(target=server.run, kwargs={"sockets": [sock]}, daemon=True)
        thread.start()
        try:
            for _ in range(100):
                if server.started:
                    break
                time.sleep(0.05)
            done = subprocess.run(["node", str(Path(__file__).with_name("amap_browser.cjs")), url, engine, mode, KEY, CODE],
                                  capture_output=True, text=True, timeout=120)
            assert done.returncode == 0, done.stdout + done.stderr
        finally:
            server.should_exit = True
            thread.join(timeout=10)
            app.state.database.close()

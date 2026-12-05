"""Synthetic phone-layout matrix for the new cards (320 / 390 px, light and dark)."""
import json
import os
import socket
import subprocess
import threading
import time
from datetime import datetime, timedelta
from pathlib import Path

import pytest
import uvicorn
from fastapi import Request
from fastapi.responses import JSONResponse

from app.hubanalytics import alerts, energy, l2, tension
from app.hubanalytics.durability import rebuild_durability
from test_extras_integration import KEY, hub, refresh_extras

MODULE = os.environ.get("PHH_P4_PLAYWRIGHT")


@pytest.mark.skipif(not MODULE, reason="set PHH_P4_PLAYWRIGHT to a pinned Playwright npm module")
@pytest.mark.parametrize("engine", ["chromium", "webkit"])
def test_new_cards_fit_phones(tmp_path, engine, monkeypatch):
    monkeypatch.setenv("PERSONAL_HEALTH_HUB_ENABLE_ANALYTICS_CANDIDATES", "1")
    app, db, day = hub(tmp_path)
    with db:
        l2.ensure_tables(db)
        l2.build_candidate_daily(db, day, "now")
        rebuild_durability(db, [], day)
    with db:
        start = datetime.fromisoformat(db.execute("SELECT start_time_utc FROM activities WHERE id=3").fetchone()[0]
                                       .replace("Z", "+00:00"))
        for minute in [m for m in range(-60, 130, 5) if not (30 <= m <= 35 or 60 <= m <= 90)]:
            db.execute("INSERT INTO cgm_readings(source_system,source_record_id,t,mg_dl,device,payload_sha256)"
                       " VALUES ('nightscout',?,?,?,'synthetic','x')",
                       (str(minute), start.timestamp() + minute * 60, 110 - (40 if 3 < minute < 20 else 0)))
    assert set(refresh_extras.refresh(db, day).values()) == {"ok"}
    with db:
        db.execute("INSERT OR REPLACE INTO derived_alerts VALUES (?,'warning',2,1,1,?,'[]','{}',?,?,'x')",
                   (day.isoformat(), json.dumps(["静息心率 66，比平时高 9 次/分", "HRV 30 ms，明显低于平时的 55 ms"]),
                    alerts.ALERT_ALGORITHM, alerts.EVIDENCE))
    draft = {"date": (day + timedelta(days=1)).isoformat(), "kind": "hard", "name": "阈值间歇", "minutes": 75,
             "content_hash": "a" * 16, "status": "draft",
             "steps": [{"name": "阈值", "minutes": 10, "low_pct": 91, "high_pct": 100, "low_w": 245, "high_w": 269}] * 6}
    low = {"text": "最近 90 天估算 eFTP 211 W（CP 样本仅 2 次骑行）；intervals.icu 估算 232 W。最大努力样本太少时会低估，"
                   "建议做一次 FTP 测试（20 分钟或 ramp）后再决定。"}

    lo, hi = energy._span(day, energy.DEFAULT_TZ)
    heart = [(lo + i * 900 + 10, 56 if i < 28 else 140 if 72 <= i < 76 else 62 + (i % 9) * 4) for i in range(84)]
    tense = tension.compute(lo, hi, heart=heart, hrv=[], steps=[], energy=[], sleep=[(lo, lo + 7 * 3600)],
                            workouts=[(lo + 72 * 900, lo + 76 * 900)],
                            base={"resting_hr": 60, "ln_sdnn": None, "ln_sdnn_sd": None})
    tense.update(name="压力", note="反映身体紧绷状态：咖啡、天热、兴奋也会让它升高，不等于心理压力，也不是诊断。")
    tense["current"]["stale"] = False

    @app.middleware("http")
    async def fixture_auth(request: Request, call_next):
        if request.cookies.get("phh_fixture") != "1":
            return await call_next(request)
        request.scope["headers"].append((b"authorization", ("Bearer " + KEY).encode()))
        if request.cookies.get("phh_user") == "1":
            request.scope["headers"].append((b"cf-access-jwt-assertion", b"synthetic-user"))
        if request.url.path == "/api/analytics/heart-zones/candidate":
            return JSONResponse({"status": "candidate", "hr_max": 193, "lthr": 178, "hr_rest": 65, "candidate_token": "t",
                                 "zones": [{"zone": 1, "min_bpm": None, "max_bpm_exclusive": 144},
                                           {"zone": 5, "min_bpm": 178, "max_bpm_exclusive": None}]})
        path = request.url.path
        if path == "/api/maps/basemap.pmtiles":
            return JSONResponse({"detail": "synthetic_no_basemap"}, status_code=404)
        if path == "/api/training-plan" and request.method == "GET":
            return JSONResponse({"drafts": [draft], "summary": {"today": day.isoformat(), "weeks": [
                {"week_start": day.isoformat(), "target_trimp": 663, "formula_trimp": 700, "capped": True,
                 "cap_factor": 1.15, "done_trimp": 120, "planned_trimp": 520, "shortfall_trimp": 23, "deload": False}]}})
        if path == "/api/analytics/tension":
            return JSONResponse(tense)
        response = await call_next(request)
        if path == "/api/analytics/energy":
            data = json.loads(b"".join([chunk async for chunk in response.body_iterator]))
            data.update(breakdown={"sleep": 41.2, "exercise": -28.0, "tension": -12.4, "rest": 3.2, "clipping": 0, "wake_anchor": -1.5},
                        drain_note="14:00–17:00 持续中度压力，额外消耗 12")
            return JSONResponse(data)
        if path == "/api/analytics/power-curve":
            data = json.loads(b"".join([chunk async for chunk in response.body_iterator]))
            data.update(low_estimate=low, curve={str(w): {"watts": 600 - i * 60} for i, w in enumerate(data["windows_s"])})
            return JSONResponse(data)
        return response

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
            done = subprocess.run(["node", str(Path(__file__).with_name("extras_browser.cjs")), url, engine],
                                  capture_output=True, text=True, timeout=180)
            assert done.returncode == 0, done.stdout + done.stderr
        finally:
            server.should_exit = True
            thread.join(timeout=10)
            app.state.database.close()

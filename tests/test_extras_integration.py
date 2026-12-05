"""The real app serves every new endpoint, behind auth, from the refresh script's tables."""
import os
import plistlib
import subprocess
import sys
from datetime import timedelta
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app.checkin import today_hkt
from app.cli import weekly_review as weekly_cli
from app.cli.outbox import write_message
from app.access_auth import AccessDenied
from app.main import create_app
from test_p4_browser import seed

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import refresh_extras  # noqa: E402

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "deploy" / "hermes"))
import phh_extras_push as forwarder  # noqa: E402

KEY = "extras-read-key"
AUTH = {"Authorization": f"Bearer {KEY}"}
GETS = ("/api/analytics/alerts", "/api/analytics/fueling", "/api/analytics/power-curve?compare=last_year",
        "/api/reviews/weekly", "/api/sleep/bedtime", "/api/training-plan", "/api/rides/1/glucose")


USER = {**AUTH, "Cf-Access-Jwt-Assertion": "synthetic-user"}


class FakeAccess:
    def verify(self, token):
        if token != "synthetic-user":
            raise AccessDenied("synthetic_denied")


def hub(tmp_path):
    day = today_hkt()
    app = create_app(tmp_path / "hub.sqlite3", read_token=KEY, access_verifier=FakeAccess())
    db = app.state.database.connection
    seed(db, day)
    with db:
        db.execute("UPDATE derived_session_features SET duration_s=3600 WHERE activity_id IN (1,3)")
        db.execute("CREATE TABLE IF NOT EXISTS cgm_readings(source_system TEXT NOT NULL, source_record_id TEXT NOT NULL,"
                   " t REAL NOT NULL, mg_dl REAL NOT NULL, device TEXT, direction TEXT, payload_sha256 TEXT NOT NULL,"
                   " ingested_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP, PRIMARY KEY(source_system, source_record_id))")
        for i in range(1, 40):
            d = (day - timedelta(days=i)).isoformat()
            db.execute("INSERT OR IGNORE INTO derived_daily_load(date_local,sessions,sessions_with_load,trimp,ctl,atl,tsb,"
                       "algorithm_version,params_hash,computed_at) VALUES (?,1,1,40,40,40,0,'x','x','x')", (d,))
    return app, db, day


def test_endpoints_require_auth_then_serve(tmp_path):
    app, db, day = hub(tmp_path)
    with TestClient(app) as client:
        for path in GETS:
            assert client.get(path).status_code == 401, path
        for path, body in (("/api/training-plan/generate", None), ("/api/power/ftp-confirm", {"watts": 200})):
            assert client.post(path, json=body).status_code == 401
        assert client.put("/api/sleep/bedtime-settings", json={"enabled": False, "time": "21:30"}).status_code == 401
        assert client.get("/api/analytics/alerts", headers=AUTH).status_code == 503
        assert refresh_extras.refresh(db, day) == dict.fromkeys(
            ("alerts", "power_bests", "weekly_review", "training_drafts"), "ok")
        for path in GETS:
            assert client.get(path, headers=AUTH).status_code == 200, path
        plan = client.post("/api/training-plan/generate", headers=AUTH)
        assert plan.status_code == 200
        assert client.get("/api/training-plan", headers=AUTH).json()["summary"]["today"] == day.isoformat()
        assert client.put("/api/sleep/bedtime-settings", headers=AUTH,
                          json={"enabled": False, "time": "22:00"}).json() == {"enabled": False, "time": "22:00"}
        # calendar writes stay off without the explicit switch
        got = client.post("/api/training-plan/push", headers=USER, json={"date": day.isoformat(), "content_hash": "0" * 16})
        assert got.status_code == 503
    app.state.database.close()


def test_jobs_run_from_a_release_layout(tmp_path):
    """Only backend/ is released: every job must be runnable as a module from there."""
    backend = Path(__file__).resolve().parents[1] / "backend"
    for name in ("refresh_extras", "alert_push", "weekly_review", "bedtime_push"):
        done = subprocess.run([sys.executable, "-B", "-m", f"app.cli.{name}", "--help"], cwd=backend,
                              capture_output=True, text=True, timeout=30,
                              env={**os.environ, "PERSONAL_HEALTH_HUB_DB": str(tmp_path / "unused.sqlite3")})
        assert done.returncode == 0, done.stderr


def test_push_jobs_write_the_outbox_and_the_forwarder_sends_once(tmp_path, monkeypatch):
    app, db, day = hub(tmp_path)
    refresh_extras.refresh(db, day)
    outbox, path = tmp_path / "outbox", app.state.database.path
    stamp = day.strftime("%Y%m%d")

    def broken(*args):
        raise OSError("disk full")

    with monkeypatch.context() as m:
        m.setattr(weekly_cli, "write_message", broken)
        with pytest.raises(OSError):
            weekly_cli.run(path, day, outbox=outbox)
    assert weekly_cli.run(path, day, outbox=outbox)          # a failed write did not mark it as sent
    assert weekly_cli.run(path, day, outbox=outbox) == ""
    assert (outbox / f"phh-weekly-{stamp}.md").read_text().startswith("每周回顾")
    first = forwarder.pending(outbox, stamp)
    assert first.startswith("每周回顾") and forwarder.pending(outbox, stamp) == ""
    write_message(outbox, "bedtime", day, "睡觉提醒：测试")
    assert forwarder.pending(outbox, stamp) == "睡觉提醒：测试"
    assert forwarder.pending(outbox, "29991231") == ""
    app.state.database.close()


@pytest.mark.parametrize("name", ["hub-daily-compute", "hub-refresh-extras", "hub-alert-push", "hub-weekly-review", "hub-bedtime-push"])
def test_launchd_drafts_point_at_runnable_modules(name):
    root = Path(__file__).resolve().parents[1]
    data = plistlib.loads((root / f"deploy/launchd/com.example.personal-health-hub.{name}.plist").read_bytes())
    args = data["ProgramArguments"]
    module = args[args.index("-m") + 1]
    assert (root / "backend" / (module.replace(".", "/") + ".py")).is_file()
    assert data["WorkingDirectory"].endswith("/hub/current/backend") and data["Label"].endswith(name)
    assert data.get("RunAtLoad", False) is False and data["StartCalendarInterval"]
    assert ("--outbox" in args) is (name not in ("hub-refresh-extras", "hub-daily-compute"))


@pytest.mark.parametrize("value,expected", [(None, None), ("production", None), ("Staging", None), ("staging", "staging")])
def test_only_an_explicit_staging_environment_is_reported(tmp_path, monkeypatch, value, expected):
    if value is None:
        monkeypatch.delenv("PERSONAL_HEALTH_HUB_ENVIRONMENT", raising=False)
    else:
        monkeypatch.setenv("PERSONAL_HEALTH_HUB_ENVIRONMENT", value)
    app, db, day = hub(tmp_path)
    with TestClient(app) as client:
        assert client.get("/api/hub/status", headers=AUTH).json().get("environment") == expected
    app.state.database.close()

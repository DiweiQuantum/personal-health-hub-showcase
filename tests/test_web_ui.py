"""Web UI (PWA) served at /app/: static shell only, no data and no credentials in it."""
from pathlib import Path

from fastapi.testclient import TestClient

from app.main import create_app

WEB = Path(__file__).resolve().parents[1] / "backend" / "app" / "web"


def test_app_shell_served_and_api_still_requires_auth(tmp_path):
    client = TestClient(create_app(db_path=tmp_path / "hub.sqlite3", read_token="t0k"))
    page = client.get("/app/")
    assert page.status_code == 200 and "健康中枢" in page.text
    assert client.get("/app/app.js").status_code == 200
    assert client.get("/app/manifest.webmanifest").status_code == 200
    assert client.get("/api/hub/status").status_code == 401
    assert client.get("/api/hub/status", headers={"Authorization": "Bearer t0k"}).status_code == 200


def test_web_files_hold_no_credentials():
    for f in WEB.iterdir():
        if f.suffix in {".js", ".html", ".css", ".webmanifest"}:
            text = f.read_text(encoding="utf-8")
            assert "Authorization" not in text and "X-HealthKit-Token" not in text and "CF-Access-Client" not in text
            assert "read-token" not in text


def test_root_redirects_to_web_ui(tmp_path):
    client = TestClient(create_app(db_path=tmp_path / "hub.sqlite3", read_token="t0k"))
    r = client.get("/", follow_redirects=False)
    assert r.status_code == 302 and r.headers["location"] == "/app/"


def test_web_ui_has_crosshair_and_no_external_resources():
    js = (WEB / "app.js").read_text(encoding="utf-8")
    assert "function scrubAt" in js and "wireCharts($view)" in js
    for f in WEB.iterdir():
        if f.suffix in {".js", ".html", ".css"}:
            text = f.read_text(encoding="utf-8")
            assert "http://" not in text and "https://" not in text.replace("https://health.", "")

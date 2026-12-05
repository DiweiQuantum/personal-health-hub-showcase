"""Read API requires a bearer read token, separate from the ingestion token (2026-11-22 hub)."""
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app.main import create_app

READ_TOKEN = "r" * 43
INGEST_TOKEN = "i" * 43
READ_PATHS = ["/api/status", "/api/activities", "/api/activities/1", "/api/metrics/summary", "/api/sync/status"]


@pytest.fixture
def client(tmp_path: Path, monkeypatch):
    monkeypatch.setenv("HEALTHKIT_INGESTION_TOKEN", INGEST_TOKEN)
    app = create_app(tmp_path / "hub.sqlite3", enable_raw=True, read_token=READ_TOKEN)
    yield TestClient(app)
    app.state.database.close()


def bearer(token):
    return {"Authorization": f"Bearer {token}"}


def test_health_stays_open_and_value_free(client):
    response = client.get("/health")
    assert response.status_code == 200
    assert response.json() == {"status": "ok", "database": "ok"}


@pytest.mark.parametrize("path", READ_PATHS)
def test_read_endpoints_reject_missing_token(client, path):
    response = client.get(path)
    assert response.status_code == 401
    assert response.headers.get("www-authenticate") == "Bearer"


@pytest.mark.parametrize("path", READ_PATHS)
@pytest.mark.parametrize("headers", [
    bearer("wrong"),
    bearer(INGEST_TOKEN),               # ingestion token must not open the read API
    {"Authorization": READ_TOKEN},      # missing scheme
    {"Authorization": f"Basic {READ_TOKEN}"},
    {"X-HealthKit-Token": READ_TOKEN},
])
def test_read_endpoints_reject_wrong_credentials(client, path, headers):
    assert client.get(path, headers=headers).status_code == 401


def test_read_endpoints_accept_read_token(client):
    assert client.get("/api/status", headers=bearer(READ_TOKEN)).json()["activity_count"] == 0
    assert client.get("/api/activities", headers=bearer(READ_TOKEN)).json()["total"] == 0
    assert client.get("/api/activities/1", headers=bearer(READ_TOKEN)).status_code == 404
    assert client.get("/api/metrics/summary", headers=bearer(READ_TOKEN)).status_code == 200
    assert client.get("/api/sync/status", headers=bearer(READ_TOKEN)).json() == {"items": []}
    assert client.get("/api/status", headers={"Authorization": f"bearer {READ_TOKEN}"}).status_code == 200


def test_read_token_does_not_open_ingestion(client):
    assert client.get("/api/v1/healthkit/status", headers={"X-HealthKit-Token": READ_TOKEN}).status_code == 401
    assert client.get("/api/v1/healthkit/status", headers={"X-HealthKit-Token": INGEST_TOKEN}).status_code == 200


def test_read_api_fails_closed_without_configured_token(tmp_path: Path, monkeypatch):
    monkeypatch.delenv("PERSONAL_HEALTH_HUB_READ_TOKEN", raising=False)
    app = create_app(tmp_path / "hub.sqlite3")
    client = TestClient(app)
    for path in READ_PATHS:
        assert client.get(path, headers=bearer("anything")).status_code == 503
    assert client.get("/health").status_code == 200
    app.state.database.close()


def test_read_token_from_environment(tmp_path: Path, monkeypatch):
    monkeypatch.setenv("PERSONAL_HEALTH_HUB_READ_TOKEN", READ_TOKEN)
    app = create_app(tmp_path / "hub.sqlite3")
    client = TestClient(app)
    assert client.get("/api/status", headers=bearer(READ_TOKEN)).status_code == 200
    assert client.get("/api/status", headers=bearer("wrong")).status_code == 401
    app.state.database.close()


def test_every_data_route_is_authenticated(client):
    """Guard: any new GET route must require a token (read or ingestion)."""
    open_paths = {"/health", "/openapi.json", "/docs", "/docs/oauth2-redirect", "/redoc", "/"}  # "/" only redirects to the static /app/ shell
    for route in client.app.routes:
        path = getattr(route, "path", "")
        if "GET" not in getattr(route, "methods", set()) or path in open_paths:
            continue
        probe = path.replace("{activity_id}", "1")
        status = client.get(probe).status_code
        assert status in (401, 503), f"{path} answered {status} without credentials"

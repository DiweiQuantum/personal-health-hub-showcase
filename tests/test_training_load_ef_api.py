"""Additive training-load EF API contract, independent of the EF implementation."""
import json
import sys
from types import ModuleType

import pytest
from fastapi.testclient import TestClient

from app.hubanalytics.jobs import ensure_tables
from app.main import create_app

READ = "r" * 43
URL = "/api/analytics/training-load"
AUTH = {"Authorization": f"Bearer {READ}"}


@pytest.fixture
def api(tmp_path):
    app = create_app(tmp_path / "hub.sqlite3", read_token=READ)
    with TestClient(app) as client:
        yield client, app.state.database.connection
    app.state.database.close()


def seed(connection, dates):
    ensure_tables(connection)
    connection.execute(
        "INSERT INTO derived_runs(job, computed_at, params_json, summary_json) VALUES (?,?,?,?)",
        ("hubanalytics", "2026-11-24T00:00:00Z", json.dumps({"load": {"k": 1.92}}),
         json.dumps({"sessions": 3})),
    )
    for day in dates:
        connection.execute(
            "INSERT INTO derived_daily_load VALUES (?,?,?,?,?,?,?,?,?,?)",
            (day, 1, 1, 12.34, 2.34, 3.45, -1.11, "v1", "hash", "2026-11-24"),
        )
    connection.commit()


def stub_builder(monkeypatch, result):
    calls = []
    module = ModuleType("app.hubanalytics.ef_trend")

    def build(connection, dates):
        calls.append((connection.execute("SELECT COUNT(*) FROM derived_daily_load").fetchone()[0], dates))
        return result

    module.build_ef_trend = build
    monkeypatch.setitem(sys.modules, module.__name__, module)
    return calls


def test_default_and_false_preserve_legacy_response(api, monkeypatch):
    client, connection = api
    seed(connection, ["2026-11-20", "2026-11-22", "2026-11-23"])
    calls = stub_builder(monkeypatch, {"sentinel": True})
    default = client.get(URL + "?days=2", headers=AUTH)
    explicit_false = client.get(URL + "?days=2&include_ef_trend=false", headers=AUTH)
    assert default.status_code == explicit_false.status_code == 200
    assert default.json() == explicit_false.json()
    body = default.json()
    assert set(body) == {"algorithm", "description", "evidence_level", "references", "caveats",
                         "computed_at", "params", "summary", "items"}
    assert [item["date"] for item in body["items"]] == ["2026-11-22", "2026-11-23"]
    assert set(body["items"][0]) == {"date", "sessions", "sessions_with_load", "trimp", "ctl", "atl", "tsb"}
    assert not calls


def test_opt_in_only_adds_builder_result_and_uses_selected_dates(api, monkeypatch):
    client, connection = api
    seed(connection, ["2026-11-23", "2026-11-20", "2026-11-22"])
    trend = {"status": "insufficient_data", "points": [None, None]}
    calls = stub_builder(monkeypatch, trend)
    baseline = client.get(URL + "?days=2", headers=AUTH).json()
    response = client.get(URL + "?days=2&include_ef_trend=true", headers=AUTH)
    assert response.status_code == 200
    body = response.json()
    assert body.pop("ef_trend") == trend
    assert body == baseline
    assert calls == [(3, ["2026-11-22", "2026-11-23"])]


def test_opt_in_passes_empty_dates_through(api, monkeypatch):
    client, connection = api
    seed(connection, [])
    calls = stub_builder(monkeypatch, {"points": []})
    response = client.get(URL + "?include_ef_trend=true", headers=AUTH)
    assert response.status_code == 200
    assert response.json()["items"] == []
    assert response.json()["ef_trend"] == {"points": []}
    assert calls == [(0, [])]


def test_opt_in_without_l2_uses_real_builder_and_preserves_load(api):
    client, connection = api
    seed(connection, ["2026-11-24"])
    baseline = client.get(URL, headers=AUTH).json()
    response = client.get(URL + "?include_ef_trend=true", headers=AUTH)
    assert response.status_code == 200
    body = response.json()
    trend = body.pop("ef_trend")
    assert body == baseline
    assert trend["status"] == "l2_unavailable"
    assert trend["series"] == []
    assert trend["evidence_level"] == "custom_unvalidated"


def test_auth_503_and_validation_unchanged_with_opt_in(api, monkeypatch):
    client, _ = api
    calls = stub_builder(monkeypatch, {})
    assert client.get(URL + "?include_ef_trend=true").status_code == 401
    response = client.get(URL + "?include_ef_trend=true", headers=AUTH)
    assert response.status_code == 503
    assert response.json() == {"detail": "analytics_not_computed"}
    assert client.get(URL + "?include_ef_trend=invalid", headers=AUTH).status_code == 422
    assert client.get(URL + "?days=0&include_ef_trend=true", headers=AUTH).status_code == 422
    assert not calls

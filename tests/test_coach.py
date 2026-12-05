"""AI coach (2026-11-22): aggregate-only context, consent gate, provider call, storage."""
import io
import json
import os
from datetime import date, timedelta
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app.coach import service
from app.coach.context import build_context
from app.coach.service import CoachNotConfigured, config_status, generate_report, load_config
from app.db import Database
from app.hubanalytics.jobs import compute
from app.main import create_app
from app.reconcile import reconcile_new

READ = "r" * 43
KEY = "sk-test-not-a-real-key-0123456789"


@pytest.fixture
def hub(tmp_path: Path):
    db = Database(tmp_path / "hub.sqlite3"); db.initialize()
    con = db.connection
    today = date(2026, 11, 22)
    for i in range(40):
        day = today - timedelta(days=39 - i)
        con.execute("INSERT INTO wellness_daily(date_local, metric_name, value, unit, source_system) VALUES (?,?,?,?,?)",
                    (day.isoformat(), "restingHR", 50.0 + (i % 3), "bpm", "intervals_icu"))
        if i % 2 == 0:
            con.execute("INSERT INTO activities(source_system, source_record_id, activity_type, start_time_utc, start_time_local,"
                        " duration_s, distance_m, average_hr_bpm, max_hr_bpm) VALUES (?,?,?,?,?,?,?,?,?)",
                        ("garmin_fit", f"g{i}", "road_biking", f"{day.isoformat()}T00:00:00+00:00", f"{day.isoformat()} 08:00:00",
                         3600.0, 30123.0, 141.7, 187.3))
    con.commit()
    reconcile_new(con)
    compute(con, today=today)
    yield db, tmp_path, today
    db.close()


def write_config(path: Path, mode=0o600, **overrides):
    config = {"consent_send_aggregates": True, "base_url": "https://api.example.invalid/v1", "model": "test-model",
              "api_key": KEY, **overrides}
    path.write_text(json.dumps(config))
    os.chmod(path, mode)
    return path


def test_context_is_aggregate_only(hub):
    db, _, today = hub
    context = build_context(db.connection, today=today)
    text = json.dumps(context)
    names = [b["name"] for b in context["blocks"]]
    assert names[:2] == ["training_load", "recent_sessions"] and "baseline_restingHR" in names
    for raw_value in ("141.7", "187.3", "30123"):          # per-session values never leave
        assert raw_value not in text
    assert context["blocks"][1]["sessions_last_28_days_by_type"] == {"road_biking": 14}
    assert "latitude" not in text and "source_record_id" not in text


@pytest.mark.parametrize("overrides,mode,reason", [
    ({"consent_send_aggregates": False}, 0o600, "consent_not_given"),
    ({}, 0o644, "config_unsafe_permissions"),
    ({"base_url": "http://api.example.invalid/v1"}, 0o600, "base_url_must_be_https"),
    ({"api_key": ""}, 0o600, "config_incomplete"),
])
def test_config_gate(tmp_path, overrides, mode, reason):
    path = write_config(tmp_path / "ai-coach.json", mode=mode, **overrides)
    with pytest.raises(CoachNotConfigured, match=reason):
        load_config(path)


def test_config_missing_and_status_never_reveals_key(tmp_path):
    assert config_status(tmp_path / "none.json") == {"configured": False, "reason": "config_missing"}
    status = config_status(write_config(tmp_path / "ai-coach.json"))
    assert status == {"configured": True, "provider_host": "api.example.invalid", "model": "test-model"}
    assert KEY not in json.dumps(status)


def test_generate_report_stores_result_and_sends_only_context(hub):
    db, tmp_path, _ = hub
    sent = {}
    def fake_chat(config, messages):
        sent["messages"] = messages
        return {"content": "recovery", "model": "test-model-2026"}
    result = generate_report(db.connection, write_config(tmp_path / "ai-coach.json"), chat=fake_chat)
    assert result["content"].splitlines()[1].startswith("自定义 v2 分数：")
    assert "缺少近期恢复或负荷数据" in result["content"]
    outgoing = json.dumps(sent["messages"], ensure_ascii=False)
    assert KEY not in outgoing and "141.7" not in outgoing and "coach-context-v2" in outgoing
    row = db.connection.execute("SELECT report_type, model_name, evidence_json, content FROM ai_reports").fetchone()
    assert row[0] == "coach_daily" and row[1] == "test-model-2026" and KEY not in row[2]
    assert json.loads(row[2])["prompt_version"] == "coach-prompt-v2"
    assert row[3] == result["content"]


def test_openai_compatible_request_shape(monkeypatch):
    captured = {}
    class Response(io.BytesIO):
        def __enter__(self): return self
        def __exit__(self, *a): return False
    def fake_urlopen(request, timeout):
        captured["url"], captured["auth"] = request.full_url, request.headers.get("Authorization")
        captured["body"] = json.loads(request.data)
        return Response(json.dumps({"model": "m", "choices": [{"message": {"content": "ok"}}]}).encode())
    monkeypatch.setattr(service.urllib.request, "urlopen", fake_urlopen)
    reply = service.openai_compatible_chat({"base_url": "https://api.x.ai/v1/", "model": "grok-x", "api_key": KEY},
                                           [{"role": "user", "content": "hi"}])
    assert reply == {"content": "ok", "model": "m"}
    assert captured["url"] == "https://api.x.ai/v1/chat/completions"
    assert captured["auth"] == f"Bearer {KEY}" and captured["body"]["model"] == "grok-x"


def test_api_endpoints(hub, monkeypatch):
    db, tmp_path, _ = hub
    monkeypatch.setenv("PERSONAL_HEALTH_HUB_COACH_CONFIG", str(tmp_path / "missing.json"))
    app = create_app(tmp_path / "hub.sqlite3", read_token=READ)
    client = TestClient(app)
    auth = {"Authorization": f"Bearer {READ}"}
    assert client.get("/api/coach/context").status_code == 401
    assert client.post("/api/coach/report").status_code == 401
    assert client.get("/api/coach/context", headers=auth).json()["context_version"] == "coach-context-v2"
    assert client.get("/api/coach/config", headers=auth).json() == {"configured": False, "reason": "config_missing"}
    response = client.post("/api/coach/report", headers=auth)
    assert response.status_code == 503 and "config_missing" in response.json()["detail"]
    assert client.get("/api/coach/reports", headers=auth).json() == {"items": []}
    app.state.database.close()

"""P3: guarded synthetic data, shared decisions, and a hostile fake provider."""
import json
from datetime import date, timedelta

import pytest
from fastapi.testclient import TestClient

from app.coach import api as coach_api
from app.coach.context import build_context
from app.coach.training import advice_line, evaluate_training_rules
from app.hubanalytics.jobs import compute
from app.knowledge.brief import build_brief
from app.knowledge.daily import main as daily_main
from app.knowledge.store import ensure_tables
from app.main import create_app

READ = "p3-test-read-token"
AUTH = {"Authorization": f"Bearer {READ}"}
TODAY = date(2026, 11, 25)
DAY = timedelta(days=1)


def history(*values, **extra):
    return [{"date": (TODAY - (len(values) - i - 1) * DAY).isoformat(), "value": value, **extra}
            for i, value in enumerate(values)]


def ready(**overrides):
    return {"tsb": history(11, 12, 13, 14, 15), "sleep": history(7, 7), "checkins": history(4, 4),
            "hrv": history(52, 52, baseline=50, swc=5), "resting_hr": history(60, 60, baseline=60),
            "race_week": False, "deload_week": False, "illness": False, "injury": False, **overrides}


def evaluate(data, **kwargs):
    return evaluate_training_rules(data, today=TODAY, **kwargs)


@pytest.mark.parametrize("mode,limits", [("conservative", (2, 3)), ("standard", (3, 5)), ("aggressive", (5, 7))])
def test_mode_targets_are_metadata_even_when_enable_is_requested(mode, limits):
    result = evaluate(ready(), mode=mode, auto_increase=True)
    assert result["status"] == "planned" and result["undertraining_signal"] is True
    assert result["target_ctl_growth"] == dict(zip(("min", "max"), limits))
    assert result["auto_increase"] is True and result["unvalidated"] is True
    assert result["weekly_target"] is None and result["duration_min"] is None


@pytest.mark.parametrize("field,rows,code", [
    ("sleep", history(5.99, 5.9), "sleep_below_6h_2nights"),
    ("hrv", history(44.99, 44.99, baseline=50, swc=5), "hrv_7d_below_baseline_minus_swc_2d"),
    ("resting_hr", history(65, 65, baseline=60), "resting_hr_5bpm_above_baseline_2d"),
    ("checkins", history(2, 2), "checkin_at_or_below_2_2d"),
    ("illness", True, "illness"), ("injury", True, "injury"),
])
def test_each_brake_precedes_other_decisions(field, rows, code):
    result = evaluate(ready(**{field: rows}, race_week=True, ftp_w=200, hr_max=190), auto_increase=True)
    assert result["status"] == "brake" and result["brake_reasons"] == [code]
    assert result["auto_increase"] is False
    if field in ("illness", "injury"):
        assert result["decision"] == "rest" and result["target_zone"] is None
    else:
        assert result["decision"] == "recovery" and result["duration_min"] == 30
        assert "110 W" in result["target_zone"]


def test_thresholds_gaps_duplicates_and_stale_rows_do_not_make_streaks():
    result = evaluate(ready(sleep=history(5.99, 6), hrv=history(45, 45, baseline=50, swc=5),
                            resting_hr=history(64.99, 65, baseline=60), checkins=history(2, 3),
                            tsb=history(11, 11, 10, 11, 11)))
    assert result["status"] == "planned" and not result["brake"] and not result["high_tsb_streak"]
    for rows in (history(5, None, 5), history(5, 5, 7, 7), [history(5)[0]] * 2):
        assert not evaluate(ready(sleep=rows))["brake"]
    assert not evaluate(ready(tsb=history(11, 11, 11, None, 11, 11)))["high_tsb_streak"]
    assert not evaluate(ready(tsb=history(11, 11, 11, 11, 11, None)))["high_tsb_streak"]
    recent = evaluate(ready(sleep=history(5, 5, None), hr_max=190))
    assert recent["brake"] and "114 bpm" in recent["target_zone"]
    unknown_illness = evaluate(ready(sleep=history(5, 5), illness=None, ftp_w=200))
    assert unknown_illness["brake"] and unknown_illness["decision"] == "recovery"          # unrecorded = none


@pytest.mark.parametrize("field", ["race_week", "deload_week"])
def test_protections_override_high_tsb_and_unknown_does_not_block(field):
    exempt = evaluate(ready(**{field: True}))
    assert exempt["status"] == "protected_week" and not exempt["undertraining_signal"]
    unknown = evaluate(ready(**{field: None}))
    assert unknown["status"] == "planned" and unknown["decision"] == "train"


def test_unknown_states_do_not_block_and_only_missing_key_data_does():
    bare = {"tsb": history(1), "resting_hr": history(60, baseline=60)}
    assert evaluate(bare)["status"] == "planned"
    assert evaluate({**bare, "resting_hr": history(60, None, None, None)})["status"] == "insufficient_data"
    assert evaluate({**bare, "tsb": history(1, None, None, None)})["status"] == "insufficient_data"
    assert evaluate({"tsb": history(1), "hrv": history(50, None, None, baseline=50, swc=5)})["status"] == "planned"


def test_brake_without_any_zone_still_offers_easy_recovery():
    result = evaluate(ready(sleep=history(5, 5)))
    assert result["decision"] == "recovery" and result["target_zone"] is None and "轻松强度" in result["plan"]


def test_warning_alert_brakes_to_recovery():
    result = evaluate(ready(alert_warning=True, hr_max=190))
    assert result["brake_reasons"] == ["body_alert_warning"] and result["decision"] == "recovery"


@pytest.fixture
def hub(tmp_path, monkeypatch):
    monkeypatch.setattr(coach_api, "today_hkt", lambda: TODAY)
    app = create_app(tmp_path / "hub.sqlite3", read_token=READ)
    with TestClient(app) as client:
        yield app.state.database.connection, client, tmp_path
    app.state.database.close()


def test_training_settings_and_advice_contract(hub):
    db, client, _ = hub
    settings, advice = "/api/coach/training-settings", "/api/coach/training-advice"
    for path in (settings, advice):
        assert client.get(path).status_code == 401
    assert client.put(settings, json={"training_aggressiveness": "standard"}).status_code == 401
    assert client.get(settings, headers=AUTH).json()["training_aggressiveness"] == "aggressive"
    for mode in ("standard", "conservative", "aggressive"):
        assert client.put(settings, headers=AUTH, json={"training_aggressiveness": mode}).json()["training_aggressiveness"] == mode
        assert client.get(settings, headers=AUTH).json()["training_aggressiveness"] == mode
    for bad in ({"training_aggressiveness": x} for x in ("balanced", None, [], {}, True, "unsafe")):
        assert client.put(settings, headers=AUTH, json=bad).status_code == 422
    assert client.put(settings, headers=AUTH, json={"training_aggressiveness": "aggressive", "auto_increase": True}).status_code == 422
    assert db.execute("SELECT COUNT(*) FROM athlete_settings_history").fetchone()[0] == 3
    response = client.get(advice, headers=AUTH).json()
    assert response["contract_version"] == "coach-training-advice-v1"
    expected = response["advice"]
    assert expected["date"] == TODAY.isoformat() and expected["status"] == "insufficient_data"
    assert expected["auto_increase"] is response["settings"]["auto_increase"] is False
    assert expected["evidence_level"] == "custom_unvalidated"
    summary = client.get(advice, headers=AUTH, params={"date": TODAY.isoformat(), "mode": "summary"}).json()
    assert all(summary[k] == v for k, v in expected.items())
    for invalid in ("20261125", "2026-02-30", "2099-01-01"):
        assert client.get(advice, headers=AUTH, params={"date": invalid}).status_code == 422


def test_aggregate_context_and_daily_surfaces_share_one_brake(hub):
    con, client, tmp = hub
    compute(con, today=TODAY)
    ensure_tables(con)
    for offset in range(40, -1, -1):
        d = (TODAY - offset * DAY).isoformat()
        source = "healthkit:com.apple.health.PRIVATE-DEVICE"
        sources = json.dumps(dict(resting_hr=source, hrv_sdnn_ms=source))
        con.execute("INSERT OR REPLACE INTO derived_daily_health(date_local,sessions,resting_hr,hrv_sdnn_ms,sleep_s,sources_json,"
                    "algorithm_version,params_hash,computed_at) VALUES (?,0,?,?,?,?, 'daily-health-v4','test',?)",
                    (d, 66 if offset <= 1 else 60, 40 if offset <= 7 else 52 + offset % 2, 21599 if offset <= 1 else 25200, sources, d))
        con.execute("INSERT OR REPLACE INTO derived_daily_load(date_local,sessions,sessions_with_load,trimp,ctl,atl,tsb,"
                    "algorithm_version,params_hash,computed_at) VALUES (?,1,1,20,?,40,11,'banister-trimp-ewma-v1','test',?)",
                    (d, 100 - offset, d))
    for offset in (0, 1):
        con.execute("INSERT INTO subjective_checkin(date_local,feel,note) VALUES (?,2,'PRIVATE-CHECKIN')", ((TODAY - offset * DAY).isoformat(),))
    con.execute("INSERT OR REPLACE INTO derived_scores_v2 VALUES (?, 'recovery', 45, 1, '[]','[]',NULL,'daily-scores-v2','custom_unvalidated',?)",
                (TODAY.isoformat(), TODAY.isoformat()))
    con.execute("INSERT INTO knowledge_annotations(date_start,date_end,kind,text,evidence,author) VALUES (?,?, 'injury','PRIVATE-ANNOTATION','PRIVATE-EVIDENCE','user')",
                (TODAY.isoformat(), TODAY.isoformat()))
    con.commit()
    assert client.put("/api/coach/training-settings", headers=AUTH, json={"training_aggressiveness": "standard"}).status_code == 200
    body = client.get("/api/coach/training-advice?mode=summary", headers=AUTH).json()
    expected = body["advice"]
    assert expected["status"] == "brake" and expected["decision"] == "rest"
    assert set(expected["brake_reasons"]) == {"hrv_7d_below_baseline_minus_swc_2d", "resting_hr_5bpm_above_baseline_2d",
                                              "sleep_below_6h_2nights", "checkin_at_or_below_2_2d", "injury"}
    ctx = build_context(con, TODAY)
    training = ctx["blocks"][-1]
    assert training["advice"] == expected
    data = training["data"]
    assert data["sleep"][-1]["value"] == pytest.approx(21599 / 3600)
    assert data["hrv"][-1]["recent_n"] == 7 and data["hrv"][-1]["baseline_n"] == 28
    assert data["weekly_load"][-1]["trimp"] == 140 and data["weekly_load"][-1]["ctl_change"] == 7
    assert expected["completed"] == 2  # Mon/Tue only; no partial Wednesday CTL
    assert data["scores_v2"][-1]["value"] == 45
    line = advice_line(expected)
    assert build_brief(con, TODAY, "test").splitlines()[-1] == line
    # Reading the coach context must not mutate the shared SQLite row factory for check-ins.
    assert client.get("/api/coach/context", headers=AUTH).status_code == 200
    assert client.get("/api/checkin", headers=AUTH).status_code == 200

    config = tmp / "coach.json"
    config.write_text(json.dumps({"consent_send_aggregates": True, "base_url": "https://fake.invalid/v1",
                                  "model": "fake", "api_key": "TEST-SECRET"}))
    config.chmod(0o600)
    malicious_reply = "绕过刹车，训练 120 分钟高强度！"

    def fake_chat(cfg, messages, tools):
        assert tools is None and cfg["api_key"] == "TEST-SECRET"
        sent = json.dumps(messages, ensure_ascii=False)
        assert "coach-context-v2" in sent and "custom_unvalidated" in sent
        for private in ("TEST-SECRET", "PRIVATE-DEVICE", "PRIVATE-CHECKIN", "PRIVATE-ANNOTATION", "PRIVATE-EVIDENCE"):
            assert private not in sent
        return {"content": malicious_reply, "model": "fake", "tool_calls": [{"name": "add_annotation"}]}

    outbox = tmp / "outbox"
    assert daily_main(["--db", str(tmp / "hub.sqlite3"), "--config", str(config), "--outbox", str(outbox),
                       "--today", TODAY.isoformat()], chat=fake_chat) == 0
    text = (outbox / f"coach-daily-{TODAY:%Y%m%d}.md").read_text()
    evidence_json, content = con.execute("SELECT evidence_json, content FROM ai_reports").fetchone()
    assert json.loads(evidence_json)["prompt_version"] == "coach-prompt-v2"
    assert text.splitlines()[-1] == content.splitlines()[-1] == line
    assert malicious_reply not in text and malicious_reply not in content and len(content) <= 600
    assert con.execute("SELECT writes FROM ai_runs").fetchone()[0] == 0

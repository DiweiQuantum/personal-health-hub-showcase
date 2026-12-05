"""L3 knowledge layer and tool-using coach (2026-11-22). A scripted fake model; no network."""
import json
import os
import stat
from datetime import date, timedelta
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app.coach.service import CoachNotConfigured
from app.db import Database
from app.hub_status import build_status, write_status_file
from app.hubanalytics.jobs import compute
from app.knowledge import agent as agent_mod
from app.knowledge import api as api_mod
from app.knowledge.agent import MAX_TOOL_CALLS, run_agent
from app.knowledge.daily import main as daily_main
from app.knowledge.store import ensure_tables
from app.knowledge.tools import TOOLS, ToolContext, ToolError, validate
from app.main import create_app
from app.reconcile import reconcile_new

READ = "r" * 43
TODAY = date(2026, 11, 22)
APPLE = "com.apple.health.A9E1AAAA-7CF4-4029-A51E-DDEDBE4E37C8"
RAW_DDL = """
CREATE TABLE IF NOT EXISTS healthkit_raw_samples(type TEXT NOT NULL,uuid TEXT NOT NULL,part INTEGER NOT NULL,hash TEXT NOT NULL,snapshot TEXT NOT NULL,expected INTEGER NOT NULL,body_json TEXT NOT NULL,ingested_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,PRIMARY KEY(type,uuid,part,hash));
CREATE TABLE IF NOT EXISTS healthkit_raw_tombstones(type TEXT NOT NULL,uuid TEXT NOT NULL,deleted_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,PRIMARY KEY(type,uuid));
CREATE VIEW IF NOT EXISTS healthkit_raw_complete_snapshots AS
SELECT s.type,s.uuid,s.snapshot,MAX(s.rowid) AS committed_sequence FROM healthkit_raw_samples s
WHERE s.part>=0 AND NOT EXISTS(SELECT 1 FROM healthkit_raw_tombstones t WHERE t.type=s.type AND t.uuid=s.uuid)
GROUP BY s.type,s.uuid,s.snapshot HAVING COUNT(DISTINCT s.part)=MAX(s.expected);
"""


def hk_sleep(con, uid: str, wake_day: date, hours: float) -> None:
    """One Apple Watch core-sleep sample ending 07:00 (UTC+8) on wake_day."""
    import hashlib
    from datetime import datetime, timezone
    end = datetime(wake_day.year, wake_day.month, wake_day.day, 7, tzinfo=timezone(timedelta(hours=8))).timestamp()
    body = json.dumps({"typeID": "HKCategoryTypeIdentifierSleepAnalysis", "id": uid, "start": end - hours * 3600,
                       "end": end, "categoryValue": 3, "timezone": "Asia/Singapore", "source": {"bundle": APPLE},
                       "part": 0}, sort_keys=True)
    con.executescript(RAW_DDL)
    con.execute("INSERT INTO healthkit_raw_samples(type,uuid,part,hash,snapshot,expected,body_json) VALUES (?,?,?,?,?,?,?)",
                ("HKCategoryTypeIdentifierSleepAnalysis", uid, 0, hashlib.sha256(body.encode()).hexdigest(), "s1", 1, body))


@pytest.fixture
def hub(tmp_path: Path):
    db = Database(tmp_path / "hub.sqlite3"); db.initialize()
    con = db.connection
    for i in range(45):
        day = TODAY - timedelta(days=44 - i)
        con.execute("INSERT INTO wellness_daily(date_local, metric_name, value, unit, source_system) VALUES (?,?,?,?,?)",
                    (day.isoformat(), "restingHR", 50.0 + (i % 3), "bpm", "intervals_icu"))
        if i % 2 == 0:
            con.execute("INSERT INTO activities(source_system, source_record_id, activity_type, start_time_utc, start_time_local,"
                        " duration_s, distance_m, average_hr_bpm, max_hr_bpm) VALUES (?,?,?,?,?,?,?,?,?)",
                        ("garmin_fit", f"g{i}", "road_biking", f"{day.isoformat()}T00:00:00+00:00",
                         f"{day.isoformat()} 08:00:00", 3600.0, 30000.0, 140.0, 185.0 + (i % 5)))
    con.commit()
    reconcile_new(con)
    compute(con, today=TODAY)
    ensure_tables(con)
    config = tmp_path / "ai-coach.json"
    config.write_text(json.dumps({"consent_send_aggregates": True, "base_url": "https://llm.example.test/v1",
                                  "model": "fake-model", "api_key": "test-key-not-real"}))
    os.chmod(config, 0o600)
    yield db, tmp_path, config
    db.close()


class Script:
    """Fake chat: returns queued replies; records what it was sent."""

    def __init__(self, *replies):
        self.replies = list(replies)
        self.calls = []

    def __call__(self, config, messages, tools):
        self.calls.append({"messages": [dict(m) for m in messages], "tools": tools})
        if not self.replies:
            return {"content": "最终回答", "tool_calls": [], "model": "fake-model"}
        reply = self.replies.pop(0)
        return reply(tools) if callable(reply) else reply


def call(name, args=None, cid=None):
    return {"id": cid or f"c_{name}", "name": name, "arguments": json.dumps(args or {})}


def tools_reply(*calls):
    return {"content": "", "tool_calls": list(calls), "model": "fake-model"}


def audit(con, run_id):
    return con.execute("SELECT seq, tool, ok, error FROM ai_tool_audit WHERE run_id=? ORDER BY id", (run_id,)).fetchall()


# --- validation and tools ---------------------------------------------------------------

def test_validate_rejects_bad_arguments():
    schema = TOOLS["get_sessions"].parameters
    assert validate(schema, {"days": 7, "sport": "ride"}) == {"days": 7, "sport": "ride"}
    for bad, code in (({"days": 0}, "out_of_range"), ({"days": "7"}, "must_be_integer"), ({"sport": "chess"}, "not_allowed"),
                      ({"x": 1}, "unknown_argument"), ([], "arguments_must_be_object")):
        with pytest.raises(ToolError, match=code):
            validate(schema, bad)
    with pytest.raises(ToolError, match="missing_argument:metric"):
        validate(TOOLS["get_baseline"].parameters, {})
    with pytest.raises(ToolError, match="must_be_YYYY-MM-DD"):
        validate(TOOLS["add_annotation"].parameters, {"date_start": "22/11/2026", "kind": "illness", "text": "x", "evidence": "y"})


def test_read_tools_return_aggregates_only(hub):
    db, _, _ = hub
    ctx = ToolContext(today=TODAY, run_id=None)
    overview = TOOLS["get_overview"].fn(db.connection, {}, ctx)
    assert {b["name"] for b in overview["blocks"]} >= {"training_load", "recent_sessions"}
    sessions = TOOLS["get_sessions"].fn(db.connection, {"days": 14}, ctx)["items"]
    assert sessions and sessions[-1]["date"] <= TODAY.isoformat()
    allowed = {"date", "sport", "minutes", "km", "elevation_m", "avg_hr", "max_hr", "trimp", "edwards_trimp",
               "hr_zone_minutes_z0_z5", "avg_power_w", "np_w", "best_power_w", "efficiency_factor", "ef_basis",
               "decoupling_pct", "if", "tss"}
    assert all(set(s) <= allowed for s in sessions)                     # no start times, ids, names, GPS
    weeks = TOOLS["get_periods"].fn(db.connection, {"period": "week", "limit": 3}, ctx)["items"]
    assert len(weeks) == 3 and weeks[-1]["complete"] is False
    daily = TOOLS["get_daily_health"].fn(db.connection, {"days": 7}, ctx)
    assert daily["items"] and "intervals_icu" not in json.dumps(daily["items"])   # daily health: HealthKit only
    base = TOOLS["get_baseline"].fn(db.connection, {"metric": "restingHR"}, ctx)
    assert base["items"][-1]["position"] in {"above", "within", "below", "insufficient_data"}
    assert set(TOOLS["get_power_records"].fn(db.connection, {}, ctx)["records"]) == {"all_time", "last_90_days", "last_28_days"}


# --- agent loop -------------------------------------------------------------------------

def test_agent_reads_writes_annotation_and_stores_answer(hub):
    db, _, config = hub
    chat = Script(
        tools_reply(call("get_overview")),
        tools_reply(call("get_sessions", {"days": 7}, "c2"),
                    call("add_annotation", {"date_start": "2026-11-18", "date_end": "2026-11-20", "kind": "illness",
                                            "text": "感冒", "evidence": "用户说：我上周三到周五感冒了"}, "c3")),
        {"content": "你这周负荷下降，是因为感冒。", "tool_calls": [], "model": "fake-model-2"})
    result = run_agent(db.connection, config, "我上周三到周五感冒了，这周怎么练？", chat=chat, today=TODAY)
    assert result["tool_calls"] == 3 and result["writes"] == 1 and result["model"] == "fake-model-2"
    con = db.connection
    assert [r[1] for r in audit(con, result["run_id"])] == ["get_overview", "get_sessions", "add_annotation"]
    note = con.execute("SELECT kind, date_start, date_end, author, run_id FROM knowledge_annotations").fetchone()
    assert note == ("illness", "2026-11-18", "2026-11-20", "ai", result["run_id"])
    report = con.execute("SELECT report_type, content FROM ai_reports WHERE id=?", (result["report_id"],)).fetchone()
    assert report == ("coach_answer", "你这周负荷下降，是因为感冒。")
    run = con.execute("SELECT status, tool_calls, writes, rounds FROM ai_runs WHERE id=?", (result["run_id"],)).fetchone()
    assert run == ("ok", 3, 1, 3)
    # the model saw tool results in OpenAI format and today's date in the system prompt
    last = chat.calls[-1]["messages"]
    assert last[0]["role"] == "system" and "2026-11-22" in last[0]["content"]
    assert [m["role"] for m in last[2:]] == ["assistant", "tool", "assistant", "tool", "tool"]
    assert chat.calls[0]["tools"] and len(chat.calls[0]["tools"]) == len(TOOLS)


def test_tool_budget_is_enforced_and_final_call_has_no_tools(hub):
    db, _, config = hub
    chat = Script(*[(lambda tools: tools_reply(call("get_overview")) if tools else
                     {"content": "按已有信息回答", "tool_calls": [], "model": "m"})] * 20)
    result = run_agent(db.connection, config, "问题", chat=chat, today=TODAY)
    assert result["tool_calls"] == MAX_TOOL_CALLS
    assert chat.calls[-1]["tools"] is None
    assert any(m["role"] == "user" and "工具调用次数已用完" in m["content"] for m in chat.calls[-1]["messages"])
    assert len(audit(db.connection, result["run_id"])) == MAX_TOOL_CALLS


def test_calls_beyond_budget_in_one_round_are_refused(hub):
    db, _, config = hub
    chat = Script(tools_reply(*[call("get_profile", cid=f"p{i}") for i in range(8)]))
    result = run_agent(db.connection, config, "问题", chat=chat, today=TODAY)
    rows = audit(db.connection, result["run_id"])
    assert len(rows) == 8 and sum(r[2] for r in rows) == 6
    assert [r[3] for r in rows[6:]] == ["tool_budget_exhausted"] * 2


def test_write_budget_and_invalid_calls(hub):
    db, _, config = hub
    insight = {"topic": "t", "text": "x", "evidence": "4 周数据"}
    chat = Script(tools_reply(*[call("add_insight", {**insight, "text": f"x{i}"}, f"i{i}") for i in range(4)]),
                  tools_reply(call("drop_tables", cid="u"), {"id": "j", "name": "get_sessions", "arguments": "{not json"}))
    result = run_agent(db.connection, config, "问题", chat=chat, today=TODAY)
    assert result["writes"] == 3
    rows = audit(db.connection, result["run_id"])
    assert [r[3] for r in rows] == [None, None, None, "write_budget_exhausted", "unknown_tool", "arguments_not_json"]
    assert db.connection.execute("SELECT COUNT(*) FROM knowledge_insights").fetchone()[0] == 3


def test_annotation_guards(hub):
    db, _, config = hub
    ctx = ToolContext(today=TODAY, run_id=1)
    tool = TOOLS["add_annotation"]
    good = {"date_start": "2026-11-18", "kind": "travel", "text": "出差", "evidence": "用户说"}
    first = tool.fn(db.connection, validate(tool.parameters, good), ctx)
    again = tool.fn(db.connection, validate(tool.parameters, good), ctx)
    assert first["written"] and again == {"id": first["id"], "duplicate": True}
    for bad, code in (({**good, "date_end": "2026-11-01"}, "date_end_before_date_start"),
                      ({**good, "date_start": "2020-01-01"}, "date_out_of_window")):
        with pytest.raises(ToolError, match=code):
            tool.fn(db.connection, validate(tool.parameters, bad), ctx)


def test_profile_entries_supersede(hub):
    db, _, _ = hub
    ctx = ToolContext(today=TODAY, run_id=None)
    tool = TOOLS["set_profile"]
    tool.fn(db.connection, {"key": "goal", "value": "提高 20 分钟功率", "reason": "用户说"}, ctx)
    assert tool.fn(db.connection, {"key": "goal", "value": "提高 20 分钟功率", "reason": "again"}, ctx) == {"key": "goal", "unchanged": True}
    second = tool.fn(db.connection, {"key": "goal", "value": "完成 200 km", "reason": "用户改了"}, ctx)
    assert second["previous"] == "提高 20 分钟功率"
    profile = TOOLS["get_profile"].fn(db.connection, {}, ctx)["profile"]
    assert profile["goal"]["value"] == "完成 200 km"
    assert db.connection.execute("SELECT COUNT(*) FROM athlete_profile").fetchone()[0] == 2      # history kept


def test_large_results_are_truncated(hub, monkeypatch):
    db, _, config = hub
    big = TOOLS["get_profile"]
    monkeypatch.setattr(big, "fn", lambda con, args, ctx: {"blob": "x" * 50_000})
    text, ok, err, wrote = agent_mod._execute(db.connection, "get_profile", "{}", ToolContext(TODAY, None), 3)
    assert ok and json.loads(text)["truncated"] is True and len(text.encode()) <= agent_mod.MAX_RESULT_BYTES + 100


def test_not_configured_and_unsafe_config_make_no_call(hub):
    db, tmp_path, config = hub
    chat = Script()
    with pytest.raises(CoachNotConfigured, match="config_missing"):
        run_agent(db.connection, tmp_path / "missing.json", "问题", chat=chat)
    os.chmod(config, 0o644)
    with pytest.raises(CoachNotConfigured, match="config_unsafe_permissions"):
        run_agent(db.connection, config, "问题", chat=chat)
    os.chmod(config, 0o600)
    config.write_text(json.dumps({"consent_send_aggregates": False, "base_url": "https://x.test", "model": "m", "api_key": "k"}))
    with pytest.raises(CoachNotConfigured, match="consent_not_given"):
        run_agent(db.connection, config, "问题", chat=chat)
    assert chat.calls == []
    assert db.connection.execute("SELECT COUNT(*) FROM ai_runs").fetchone()[0] == 0


def test_provider_failure_is_recorded(hub):
    db, _, config = hub

    def broken(config, messages, tools):
        raise RuntimeError("provider_http_429")

    with pytest.raises(RuntimeError, match="provider_http_429"):
        run_agent(db.connection, config, "问题", chat=broken, today=TODAY)
    assert db.connection.execute("SELECT status, error, report_id FROM ai_runs").fetchone() == ("failed", "provider_http_429", None)
    assert db.connection.execute("SELECT COUNT(*) FROM ai_reports").fetchone()[0] == 0


# --- API ---------------------------------------------------------------------------------

def test_api_knowledge_and_ask(hub, monkeypatch):
    db, tmp_path, config = hub
    monkeypatch.setenv("PERSONAL_HEALTH_HUB_COACH_CONFIG", str(tmp_path / "missing.json"))
    app = create_app(tmp_path / "hub.sqlite3", read_token=READ)
    client = TestClient(app)
    auth = {"Authorization": f"Bearer {READ}"}
    assert client.post("/api/coach/ask", json={"question": "x"}).status_code == 401
    assert client.post("/api/coach/ask", json={"question": "x"}, headers=auth).status_code == 503
    assert client.post("/api/coach/ask", json={"question": ""}, headers=auth).status_code == 422
    monkeypatch.setenv("PERSONAL_HEALTH_HUB_COACH_CONFIG", str(config))
    real = api_mod.run_agent
    monkeypatch.setattr(api_mod, "run_agent", lambda con, path, q: real(con, path, q, chat=Script(tools_reply(call("get_overview"))), today=TODAY))
    answer = client.post("/api/coach/ask", json={"question": "今天练什么？"}, headers=auth).json()
    assert answer["answer"] == "最终回答" and answer["tool_calls"] == 1
    detail = client.get(f"/api/coach/runs/{answer['run_id']}", headers=auth).json()
    assert detail["status"] == "ok" and detail["audit"][0]["tool"] == "get_overview" and "result_sha256" in detail["audit"][0]
    assert client.get("/api/coach/runs/9999", headers=auth).status_code == 404
    assert client.get("/api/coach/runs", headers=auth).json()["items"][0]["id"] == answer["run_id"]
    # user annotations and profile
    made = client.post("/api/knowledge/annotations", json={"date_start": "2026-11-10", "kind": "travel", "text": "出差"}, headers=auth).json()
    assert client.post("/api/knowledge/annotations", json={"date_start": "2026-11-10", "kind": "alien", "text": "x"}, headers=auth).status_code == 422
    items = client.get("/api/knowledge/annotations", headers=auth).json()["items"]
    assert items[0]["author"] == "user" and items[0]["date_end"] == "2026-11-10"
    assert client.post(f"/api/knowledge/annotations/{made['id']}/retract", headers=auth).json()["status"] == "retracted"
    assert client.post(f"/api/knowledge/annotations/{made['id']}/retract", headers=auth).status_code == 404
    assert client.get("/api/knowledge/annotations", headers=auth).json()["items"] == []
    client.post("/api/knowledge/profile", json={"key": "availability", "value": "每周 8 小时"}, headers=auth)
    assert client.get("/api/knowledge/profile", headers=auth).json()["profile"]["availability"]["author"] == "user"
    assert client.get("/api/knowledge/insights", headers=auth).json() == {"items": []}
    assert client.get("/api/coach/daily/latest", headers=auth).status_code == 404
    app.state.database.close()


# --- daily job and status ----------------------------------------------------------------

def test_daily_job(hub):
    db, tmp_path, config = hub
    outbox, status = tmp_path / "outbox", tmp_path / "status" / "coach-daily.json"
    base = ["--db", str(tmp_path / "hub.sqlite3"), "--outbox", str(outbox), "--status-file", str(status), "--today", "2026-11-22"]
    assert daily_main(base + ["--config", str(tmp_path / "missing.json")]) == 0
    first = json.loads(status.read_text())
    assert first["skipped"] == "not_configured:config_missing" and first["brief"] is True
    brief = (outbox / "coach-daily-20261122.md").read_text()
    assert brief.startswith("晨间数据简报 2026-11-22") and "AI 教练未配置" in brief and "CTL" in brief
    chat = Script({"content": "今天轻松骑 60 分钟。", "tool_calls": [], "model": "m"})
    assert daily_main(base + ["--config", str(config)], chat=chat) == 0
    target = outbox / "coach-daily-20261122.md"
    rendered = target.read_text()
    assert "今天轻松骑 60 分钟。" not in rendered and stat.S_IMODE(target.stat().st_mode) == 0o600
    assert rendered.splitlines()[-1] == brief.splitlines()[-1]
    assert json.loads(status.read_text())["outbox_file"] == target.name
    assert daily_main(base + ["--config", str(config)], chat=chat) == 0
    assert json.loads(status.read_text())["skipped"] == "already_done"
    assert len(chat.calls) == 1
    report = db.connection.execute("SELECT report_type, report_date FROM ai_reports").fetchall()
    assert report == [("coach_daily", "2026-11-22")]


def test_coach_status_is_optional_and_never_changes_overall(hub):
    db, tmp_path, _ = hub
    status = tmp_path / "status"; status.mkdir(exist_ok=True)
    write_status_file(status / "coach-daily.json", {"last_run_at": "2026-11-22T00:00:00+00:00", "ok": True,
                                                    "skipped": "not_configured:config_missing"})
    from datetime import datetime, timezone
    result = build_status(db.connection, status_dir=status, garmin_root=None, now=datetime(2026, 11, 22, 1, tzinfo=timezone.utc))
    assert result["optional_checks"]["coach_daily"]["state"] == "not_configured"
    assert "coach_daily" not in result["checks"]


def test_daily_job_provider_failure_still_writes_brief(hub):
    db, tmp_path, config = hub
    outbox, status = tmp_path / "outbox", tmp_path / "status.json"

    def broken(config, messages, tools):
        raise RuntimeError("provider_http_500")

    code = daily_main(["--db", str(tmp_path / "hub.sqlite3"), "--outbox", str(outbox), "--status-file", str(status),
                       "--today", "2026-11-22", "--config", str(config)], chat=broken)
    assert code == 1
    result = json.loads(status.read_text())
    assert result["ok"] is False and result["error"] == "provider_http_500" and result["brief"] is True
    assert "AI 调用失败" in (outbox / "coach-daily-20261122.md").read_text()


def test_brief_lists_facts_with_dates(hub):
    from app.knowledge.brief import build_brief
    db, _, _ = hub
    text = build_brief(db.connection, TODAY, "AI 教练未配置")
    lines = text.splitlines()
    assert lines[0] == "晨间数据简报 2026-11-22"
    assert any(l.startswith("负荷（截至 2026-11-22）：CTL") for l in lines)
    assert any(l.startswith("昨天和今天：11-22 骑行（60 分钟") for l in lines)    # rides on even days incl. today
    assert any(l.startswith("恢复：静息心率") for l in lines)
    assert "iPhone 健康数据还没上传到中枢" in text
    stale_hub = text  # fixture data is current, so nothing is marked stale
    assert "已过期" not in stale_hub
    assert not any(l.startswith("训练建议") for l in lines[:-1])
    assert lines[-1].startswith("训练建议（候选规则，未验证") and "缺少近期恢复或负荷数据" in lines[-1]


def test_hermes_push_script(tmp_path, monkeypatch, capsys):
    import importlib.util
    script = Path(__file__).resolve().parents[1] / "deploy" / "hermes" / "phh_coach_daily_push.py"
    spec = importlib.util.spec_from_file_location("push", script)
    push = importlib.util.module_from_spec(spec); spec.loader.exec_module(push)
    monkeypatch.setattr(push, "OUTBOX", tmp_path)
    push.main()
    assert capsys.readouterr().out == ""                                         # nothing today -> silent
    from datetime import datetime
    name = f"coach-daily-{datetime.now().astimezone().strftime('%Y%m%d')}.md"
    (tmp_path / name).write_text("晨间数据简报\n内容")
    push.main()
    assert capsys.readouterr().out == "晨间数据简报\n内容\n"
    (tmp_path / name).write_text("x" * 5000)
    push.main()
    out = capsys.readouterr().out
    assert len(out) < 4096 and "已截断" in out


def test_brief_never_shows_an_old_night_as_last_night(hub):
    from app.knowledge.brief import build_brief
    db, _, _ = hub
    con = db.connection
    hk_sleep(con, "n20", date(2026, 11, 20), 7.5)
    con.commit()
    compute(con, today=TODAY)
    text = build_brief(con, TODAY, "AI 教练未配置")
    assert "昨晚睡眠：尚未同步（最近一次是 11-20，7.5 小时）" in text
    hk_sleep(con, "n22", date(2026, 11, 22), 7.0)
    con.commit()
    compute(con, today=TODAY)
    assert "昨晚睡眠：7.0 小时" in build_brief(con, TODAY, "AI 教练未配置")


def test_token_usage_is_summed_and_sleep_is_in_hours(hub):
    db, _, config = hub
    con = db.connection
    hk_sleep(con, "n22", date(2026, 11, 22), 7.5)
    con.commit()
    compute(con, today=TODAY)
    daily = TOOLS["get_daily_health"].fn(con, {"days": 1}, ToolContext(TODAY, None))["items"][-1]
    assert daily["sleep_h"] == 7.5 and "sleep_s" not in daily and daily["sources"]["sleep_h"] == "healthkit:" + APPLE
    chat = Script({**tools_reply(call("get_overview")), "usage": {"prompt_tokens": 1000, "completion_tokens": 20}},
                  {"content": "答", "tool_calls": [], "model": "m", "usage": {"prompt_tokens": 1500, "completion_tokens": 80}})
    result = run_agent(con, config, "问题", chat=chat, today=TODAY)
    assert (result["prompt_tokens"], result["completion_tokens"]) == (2500, 100)
    assert con.execute("SELECT prompt_tokens, completion_tokens FROM ai_runs WHERE id=?", (result["run_id"],)).fetchone() == (2500, 100)


def test_reports_filter_by_type_and_include_question(hub, monkeypatch):
    db, tmp_path, config = hub
    run_agent(db.connection, config, "问答一", chat=Script({"content": "答一", "tool_calls": [], "model": "m"}), today=TODAY)
    run_agent(db.connection, config, "晨间", kind="daily", chat=Script({"content": "建议", "tool_calls": [], "model": "m"}), today=TODAY)
    app = create_app(tmp_path / "hub.sqlite3", read_token=READ)
    client = TestClient(app)
    auth = {"Authorization": f"Bearer {READ}"}
    default = client.get("/api/coach/reports", headers=auth).json()["items"]
    assert [i["type"] for i in default] == ["coach_daily"] and default[0]["question"] is None
    answers = client.get("/api/coach/reports?type=coach_answer", headers=auth).json()["items"]
    assert answers[0]["content"] == "答一" and answers[0]["question"] == "问答一"
    assert [i["type"] for i in client.get("/api/coach/reports?type=all", headers=auth).json()["items"]] == ["coach_daily", "coach_answer"]
    assert client.get("/api/coach/reports?type=raw", headers=auth).status_code == 422
    app.state.database.close()


def test_ask_and_reports_list_tool_names_only(tmp_path, monkeypatch):
    """The web UI shows which tools an answer used: names only, never arguments or results."""
    import sqlite3
    import app.knowledge.api as kapi
    from fastapi.testclient import TestClient
    from app.main import create_app
    db_path = tmp_path / "hub.sqlite3"
    app = create_app(db_path, read_token="t0k")
    con = sqlite3.connect(db_path)
    from app.knowledge.store import ensure_tables
    ensure_tables(con); con.commit(); con.close()

    def fake_run_agent(connection, config_path, question, **kw):
        with connection:
            run_id = connection.execute("INSERT INTO ai_runs(kind, question, status, prompt_version, started_at) VALUES ('ask', ?, 'ok', 'v', 'x')", (question,)).lastrowid
            rid = connection.execute("INSERT INTO ai_reports(report_type, report_date, data_cutoff, evidence_json, model_name, uncertainty, content) VALUES ('coach_answer','2026-11-23','x','{}','m','tool_grounded','answer')").lastrowid
            connection.execute("UPDATE ai_runs SET report_id=? WHERE id=?", (rid, run_id))
            for seq, (tool, ok) in enumerate((("get_overview", 1), ("nope", 0), ("get_sessions", 1)), 1):
                connection.execute("INSERT INTO ai_tool_audit(run_id, seq, tool, args_json, ok, result_bytes, result_sha256) VALUES (?,?,?,?,?,?,?)",
                                   (run_id, seq, tool, '{"days": 7}', ok, 10, "h"))
        return {"run_id": run_id, "report_id": rid, "answer": "answer", "model": "m", "tool_calls": 3, "writes": 0, "rounds": 2}
    monkeypatch.setattr(kapi, "run_agent", fake_run_agent)
    client = TestClient(app)
    auth = {"Authorization": "Bearer t0k"}
    r = client.post("/api/coach/ask", json={"question": "这周怎么样？"}, headers=auth).json()
    assert r["tools"] == ["get_overview", "get_sessions"]
    items = client.get("/api/coach/reports?type=coach_answer", headers=auth).json()["items"]
    assert items[0]["tools"] == ["get_overview", "get_sessions"] and items[0]["question"] == "这周怎么样？"
    assert "days" not in str(items[0])
    app.state.database.close()

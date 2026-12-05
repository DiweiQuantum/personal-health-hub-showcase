"""Chat threads and the streamed answer (2026-11-23)."""
import io
import json

import pytest
from fastapi.testclient import TestClient

from app.knowledge import agent as agent_mod
from app.knowledge import api as api_mod
from app.knowledge.agent import Cancelled, _stream_reply, _trim_history, run_agent
from app.main import create_app

from test_l3 import READ, TODAY, call, hub, tools_reply  # noqa: F401  (fixture)

AUTH = {"Authorization": f"Bearer {READ}"}


class StreamScript:
    """Fake streaming chat: each reply is (text pieces, tool calls); records the messages it was sent."""

    def __init__(self, *replies):
        self.replies = list(replies)
        self.sent = []

    def __call__(self, config, messages, tools, on_delta=None, cancelled=None):
        self.sent.append([dict(m) for m in messages])
        pieces, calls = self.replies.pop(0) if self.replies else (["最终", "回答"], [])
        for p in pieces:
            if on_delta:
                on_delta(p)
        return {"content": "".join(pieces), "tool_calls": calls, "model": "fake-model", "usage": {}}


def parse_sse(text):
    out = []
    for block in text.split("\n\n"):
        lines = [l for l in block.splitlines() if l and not l.startswith(":")]
        if not lines:
            continue
        event = next(l[7:] for l in lines if l.startswith("event: "))
        data = json.loads(next(l[6:] for l in lines if l.startswith("data: ")))
        out.append((event, data))
    return out


def test_run_agent_emits_tool_reset_and_delta(hub):
    db, _, config = hub
    events = []
    chat = StreamScript((["我先看看"], [call("get_overview")]), (["状态", "不错"], []))
    result = run_agent(db.connection, config, "今天怎么样", chat=chat, today=TODAY,
                       on_event=lambda k, d: events.append((k, d)))
    assert result["answer"] == "状态不错"
    kinds = [k for k, _ in events]
    assert kinds == ["delta", "reset", "tool", "tool", "delta", "delta"]
    assert events[2][1] == {"name": "get_overview", "label": "训练负荷和整体状态", "status": "start"}
    assert events[3][1]["status"] == "done" and events[3][1]["ok"] is True


def test_non_streaming_reply_is_sent_as_one_delta(hub):
    db, _, config = hub
    events = []

    def plain(config, messages, tools, on_delta=None, cancelled=None):   # provider ignored stream=true
        return {"content": "一次性回答", "tool_calls": [], "model": "m", "usage": {}}

    run_agent(db.connection, config, "q", chat=plain, today=TODAY, on_event=lambda k, d: events.append((k, d)))
    assert events == [("delta", {"text": "一次性回答"})]


def test_history_is_sent_and_trimmed(hub):
    db, _, config = hub
    chat = StreamScript()
    history = [{"role": "assistant", "content": "孤立的回答"}, {"role": "user", "content": "上周练得怎样"},
               {"role": "assistant", "content": "上周 6 小时"}]
    run_agent(db.connection, config, "那这周呢", chat=chat, today=TODAY, history=history, on_event=lambda k, d: None)
    roles = [(m["role"], m["content"]) for m in chat.sent[0][1:]]
    assert roles == [("user", "上周练得怎样"), ("assistant", "上周 6 小时"), ("user", "那这周呢")]
    long = [{"role": "user", "content": "x" * 9000}, {"role": "assistant", "content": "y" * 9000},
            {"role": "user", "content": "z"}]
    assert [m["content"][0] for m in _trim_history(long)] == ["z"]  # older turns over the size cap are dropped


def test_cancelled_run_is_recorded(hub):
    db, _, config = hub
    flag = {"stop": False}

    def chat(config, messages, tools, on_delta=None, cancelled=None):
        flag["stop"] = True
        return {"content": "", "tool_calls": [call("get_overview")], "model": "m", "usage": {}}

    with pytest.raises(Cancelled):
        run_agent(db.connection, config, "q", chat=chat, today=TODAY, on_event=lambda k, d: None,
                  cancelled=lambda: flag["stop"])
    assert db.connection.execute("SELECT status FROM ai_runs ORDER BY id DESC LIMIT 1").fetchone()[0] == "cancelled"


def test_stream_parser_assembles_text_and_tool_calls():
    lines = [
        b'data: {"model":"m1","choices":[{"delta":{"content":"\xe4\xbd\xa0"}}]}\n', b"\n",
        b'data: {"choices":[{"delta":{"tool_calls":[{"index":0,"id":"c1","function":{"name":"get_","arguments":"{\\"da"}}]}}]}\n',
        b'data: {"choices":[{"delta":{"tool_calls":[{"index":0,"function":{"name":"overview","arguments":"ys\\":7}"}}]}}]}\n',
        b'data: {"choices":[],"usage":{"prompt_tokens":10,"completion_tokens":3}}\n', b"data: [DONE]\n"]
    seen = []
    reply = _stream_reply(io.BytesIO(b"".join(lines)), seen.append, None, "fallback")
    assert seen == ["你"] and reply["content"] == "你" and reply["model"] == "m1"
    assert reply["tool_calls"] == [{"id": "c1", "name": "get_overview", "arguments": '{"days":7}'}]
    assert reply["usage"] == {"prompt_tokens": 10, "completion_tokens": 3}
    with pytest.raises(Cancelled):
        _stream_reply(io.BytesIO(b"".join(lines)), seen.append, lambda: True, "f")


def test_chat_endpoint_threads(hub, monkeypatch):
    db, tmp_path, config = hub
    monkeypatch.setenv("PERSONAL_HEALTH_HUB_COACH_CONFIG", str(tmp_path / "missing.json"))
    app = create_app(tmp_path / "hub.sqlite3", read_token=READ)
    client = TestClient(app)
    assert client.post("/api/coach/chat", json={"message": "x"}).status_code == 401
    assert client.post("/api/coach/chat", json={"message": "x"}, headers=AUTH).status_code == 503
    monkeypatch.setenv("PERSONAL_HEALTH_HUB_COACH_CONFIG", str(config))
    scripts = [StreamScript(([], [call("get_overview")]), (["这周", "负荷适中"], [])), StreamScript((["那就休息"], []))]
    real = api_mod.run_agent
    monkeypatch.setattr(api_mod, "run_agent", lambda con, path, q, **kw: real(con, path, q, chat=scripts.pop(0), today=TODAY, **kw))

    first = client.post("/api/coach/chat", json={"message": "这周练得怎么样？"}, headers=AUTH)
    assert first.status_code == 200 and first.headers["content-type"].startswith("text/event-stream")
    events = parse_sse(first.text)
    assert events[0][0] == "thread" and events[0][1]["title"] == "这周练得怎么样？"
    thread_id = events[0][1]["thread_id"]
    assert [e for e, _ in events] == ["thread", "tool", "tool", "delta", "delta", "done"]
    assert events[-1][1]["tools"] == ["get_overview"]

    second = parse_sse(client.post("/api/coach/chat", json={"message": "那明天呢", "thread_id": thread_id}, headers=AUTH).text)
    assert second[-1][0] == "done" and second[-1][1]["thread_id"] == thread_id

    detail = client.get(f"/api/coach/threads/{thread_id}", headers=AUTH).json()
    assert [(m["role"], m["content"]) for m in detail["messages"]] == [
        ("user", "这周练得怎么样？"), ("assistant", "这周负荷适中"), ("user", "那明天呢"), ("assistant", "那就休息")]
    assert detail["messages"][1]["tools"] == ["get_overview"] and detail["messages"][3]["tools"] == []
    listing = client.get("/api/coach/threads", headers=AUTH).json()["items"]
    assert listing[0]["id"] == thread_id and listing[0]["message_count"] == 4 and listing[0]["last_preview"] == "那就休息"

    assert client.post(f"/api/coach/threads/{thread_id}/archive", headers=AUTH).json()["status"] == "archived"
    assert client.get("/api/coach/threads", headers=AUTH).json()["items"] == []
    assert client.post("/api/coach/chat", json={"message": "x", "thread_id": thread_id}, headers=AUTH).status_code == 404
    assert client.post(f"/api/coach/threads/{thread_id}/archive", headers=AUTH).status_code == 404
    app.state.database.close()


def test_chat_endpoint_reports_provider_error(hub, monkeypatch):
    db, tmp_path, config = hub
    monkeypatch.setenv("PERSONAL_HEALTH_HUB_COACH_CONFIG", str(config))

    def broken(config, messages, tools, on_delta=None, cancelled=None):
        raise RuntimeError("provider_http_500")

    real = api_mod.run_agent
    monkeypatch.setattr(api_mod, "run_agent", lambda con, path, q, **kw: real(con, path, q, chat=broken, today=TODAY, **kw))
    app = create_app(tmp_path / "hub.sqlite3", read_token=READ)
    events = parse_sse(TestClient(app).post("/api/coach/chat", json={"message": "x"}, headers=AUTH).text)
    assert [e for e, _ in events] == ["thread", "error"] and events[1][1] == {"code": "provider_http_500"}
    app.state.database.close()

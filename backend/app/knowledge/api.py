"""L3 endpoints (read token). Each request uses its own SQLite connection so agent runs and
annotation writes never share a transaction with the HealthKit ingestion connection.

POST /api/coach/ask                         {"question": "..."} -> tool-grounded answer (503 until configured)
POST /api/coach/chat                        {"message", "thread_id"?} -> text/event-stream, multi-turn:
                                            thread, tool (start/done), delta, reset, done | error
GET  /api/coach/threads?limit=              conversations, newest first
GET  /api/coach/threads/{id}                one conversation with its messages
POST /api/coach/threads/{id}/archive        hide a conversation (kept in the database)
GET  /api/coach/runs?limit=                 recent runs (status, model, budget used)
GET  /api/coach/runs/{id}                   one run with its tool-call audit
GET  /api/coach/daily/latest                newest morning recommendation
GET  /api/knowledge/annotations?days=       dated events (AI and user)
POST /api/knowledge/annotations             user-authored annotation
POST /api/knowledge/annotations/{id}/retract
GET  /api/knowledge/profile                 current profile (newest entry per key)
POST /api/knowledge/profile                 user-authored profile entry
GET  /api/knowledge/insights
"""
from __future__ import annotations

import asyncio
import json
import queue
import sqlite3
import threading
from contextlib import closing
from datetime import date, timedelta
from pathlib import Path
from typing import Any

from fastapi import FastAPI, HTTPException, Query
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, ConfigDict, Field

from ..coach.api import default_config_path
from ..coach.service import CoachNotConfigured, load_config
from .agent import Cancelled, run_agent
from .store import ANNOTATION_KINDS, PROFILE_KEYS, current_profile, ensure_tables


class Ask(BaseModel):
    model_config = ConfigDict(extra="forbid")
    question: str = Field(min_length=1, max_length=1000)


class ChatIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    message: str = Field(min_length=1, max_length=4000)
    thread_id: int | None = Field(default=None, ge=1)


TITLE_CHARS = 30
KEEPALIVE_S = 15.0


def _sse(event: str, data: dict[str, Any]) -> bytes:
    return f"event: {event}\ndata: {json.dumps(data, ensure_ascii=False)}\n\n".encode()


def _now() -> str:
    from datetime import datetime, timezone
    return datetime.now(timezone.utc).isoformat()


class Annotation(BaseModel):
    model_config = ConfigDict(extra="forbid")
    date_start: date
    date_end: date | None = None
    kind: str = Field(pattern="^(" + "|".join(ANNOTATION_KINDS) + ")$")
    text: str = Field(min_length=1, max_length=300)


class ProfileEntry(BaseModel):
    model_config = ConfigDict(extra="forbid")
    key: str = Field(pattern="^(" + "|".join(PROFILE_KEYS) + ")$")
    value: str = Field(min_length=1, max_length=400)


def _rows(con: sqlite3.Connection, sql: str, args: tuple = ()) -> list[dict[str, Any]]:
    cur = con.execute(sql, args)
    names = [d[0] for d in cur.description]
    return [dict(zip(names, r)) for r in cur.fetchall()]


def register_knowledge_routes(app: FastAPI, db_path: Path, read_auth: list) -> None:
    def connect() -> sqlite3.Connection:
        con = sqlite3.connect(db_path, timeout=30)
        con.execute("PRAGMA busy_timeout=30000")
        ensure_tables(con)
        return con

    @app.post("/api/coach/ask", dependencies=read_auth)
    def ask(body: Ask) -> dict[str, Any]:
        with closing(connect()) as con:
            try:
                result = run_agent(con, default_config_path(), body.question.strip())
                # tool names only (no arguments or results), so the UI can say what the AI looked at
                result["tools"] = [r[0] for r in con.execute(
                    "SELECT tool FROM ai_tool_audit WHERE run_id=? AND ok=1 ORDER BY seq", (result["run_id"],))]
                return result
            except CoachNotConfigured as exc:
                raise HTTPException(status_code=503, detail=f"coach_not_configured:{exc}") from None
            except RuntimeError as exc:
                raise HTTPException(status_code=502, detail=str(exc)[:80]) from None

    @app.post("/api/coach/chat", dependencies=read_auth)
    async def chat(body: ChatIn) -> StreamingResponse:
        text = body.message.strip()
        if not text:
            raise HTTPException(status_code=422, detail="empty_message")
        config_path = default_config_path()
        try:
            load_config(config_path)          # fail before the stream starts, as a plain 503
        except CoachNotConfigured as exc:
            raise HTTPException(status_code=503, detail=f"coach_not_configured:{exc}") from None
        with closing(connect()) as con, con:
            if body.thread_id is None:
                title = text.splitlines()[0][:TITLE_CHARS] + ("…" if len(text) > TITLE_CHARS else "")
                thread_id = con.execute("INSERT INTO ai_threads(title, created_at, updated_at) VALUES (?,?,?)",
                                        (title, _now(), _now())).lastrowid
                history: list[dict[str, str]] = []
            else:
                row = con.execute("SELECT title FROM ai_threads WHERE id=? AND status='active'", (body.thread_id,)).fetchone()
                if row is None:
                    raise HTTPException(status_code=404, detail="thread_not_found")
                thread_id, title = body.thread_id, row[0]
                history = _rows(con, "SELECT role, content FROM ai_messages WHERE thread_id=? ORDER BY id", (thread_id,))
            con.execute("INSERT INTO ai_messages(thread_id, role, content, created_at) VALUES (?,?,?,?)",
                        (thread_id, "user", text, _now()))
            con.execute("UPDATE ai_threads SET updated_at=? WHERE id=?", (_now(), thread_id))

        events: queue.Queue = queue.Queue()
        stop = threading.Event()

        def worker() -> None:
            con = connect()
            try:
                result = run_agent(con, config_path, text, history=history, thread_id=thread_id,
                                   on_event=lambda kind, data: events.put((kind, data)), cancelled=stop.is_set)
                tools = [r[0] for r in con.execute(
                    "SELECT tool FROM ai_tool_audit WHERE run_id=? AND ok=1 ORDER BY seq", (result["run_id"],))]
                with con:
                    message_id = con.execute(
                        "INSERT INTO ai_messages(thread_id, role, content, run_id, created_at) VALUES (?,?,?,?,?)",
                        (thread_id, "assistant", result["answer"], result["run_id"], _now())).lastrowid
                    con.execute("UPDATE ai_threads SET updated_at=? WHERE id=?", (_now(), thread_id))
                events.put(("done", {"run_id": result["run_id"], "message_id": message_id, "thread_id": thread_id,
                                     "tools": tools, "model": result["model"]}))
            except Cancelled:
                pass
            except CoachNotConfigured as exc:
                events.put(("error", {"code": f"coach_not_configured:{exc}"}))
            except RuntimeError as exc:
                events.put(("error", {"code": str(exc)[:80]}))
            except Exception as exc:  # never a traceback to the client
                events.put(("error", {"code": f"internal:{type(exc).__name__}"}))
            finally:
                con.close()
                events.put(None)

        threading.Thread(target=worker, name=f"coach-chat-{thread_id}", daemon=True).start()

        async def stream():
            try:
                yield _sse("thread", {"thread_id": thread_id, "title": title})
                idle = 0.0
                while True:
                    try:
                        item = events.get_nowait()
                    except queue.Empty:
                        await asyncio.sleep(0.05)
                        idle += 0.05
                        if idle >= KEEPALIVE_S:
                            idle = 0.0
                            yield b": keepalive\n\n"
                        continue
                    idle = 0.0
                    if item is None:
                        break
                    yield _sse(*item)
            finally:          # client went away (or stream finished): stop the run at its next check
                stop.set()

        return StreamingResponse(stream(), media_type="text/event-stream",
                                 headers={"Cache-Control": "no-cache, no-transform", "X-Accel-Buffering": "no"})

    @app.get("/api/coach/threads", dependencies=read_auth)
    def threads(limit: int = Query(30, ge=1, le=200)) -> dict[str, Any]:
        with closing(connect()) as con:
            items = _rows(con, "SELECT t.id, t.title, t.created_at, t.updated_at,"
                               " (SELECT COUNT(*) FROM ai_messages m WHERE m.thread_id=t.id) AS message_count,"
                               " (SELECT substr(content, 1, 80) FROM ai_messages m WHERE m.thread_id=t.id"
                               "  ORDER BY id DESC LIMIT 1) AS last_preview"
                               " FROM ai_threads t WHERE t.status='active' ORDER BY t.updated_at DESC, t.id DESC LIMIT ?",
                          (limit,))
            return {"items": items}

    @app.get("/api/coach/threads/{thread_id}", dependencies=read_auth)
    def thread_detail(thread_id: int) -> dict[str, Any]:
        with closing(connect()) as con:
            rows = _rows(con, "SELECT id, title, status, created_at, updated_at FROM ai_threads WHERE id=?", (thread_id,))
            if not rows:
                raise HTTPException(status_code=404, detail="thread_not_found")
            messages = _rows(con, "SELECT id, role, content, run_id, created_at FROM ai_messages WHERE thread_id=? ORDER BY id",
                             (thread_id,))
            for m in messages:
                m["tools"] = [r[0] for r in con.execute(
                    "SELECT tool FROM ai_tool_audit WHERE run_id=? AND ok=1 ORDER BY seq", (m["run_id"],))] if m["run_id"] else []
            return {**rows[0], "messages": messages}

    @app.post("/api/coach/threads/{thread_id}/archive", dependencies=read_auth)
    def archive_thread(thread_id: int) -> dict[str, Any]:
        with closing(connect()) as con, con:
            cur = con.execute("UPDATE ai_threads SET status='archived', updated_at=? WHERE id=? AND status='active'",
                              (_now(), thread_id))
            if cur.rowcount == 0:
                raise HTTPException(status_code=404, detail="thread_not_found")
            return {"id": thread_id, "status": "archived"}

    @app.get("/api/coach/runs", dependencies=read_auth)
    def runs(limit: int = Query(20, ge=1, le=200)) -> dict[str, Any]:
        with closing(connect()) as con:
            return {"items": _rows(con, "SELECT id, kind, status, model, provider_host, prompt_version, tool_calls, writes,"
                                        " rounds, prompt_tokens, completion_tokens, error, report_id, started_at, finished_at FROM ai_runs ORDER BY id DESC LIMIT ?", (limit,))}

    @app.get("/api/coach/runs/{run_id}", dependencies=read_auth)
    def run_detail(run_id: int) -> dict[str, Any]:
        with closing(connect()) as con:
            rows = _rows(con, "SELECT * FROM ai_runs WHERE id=?", (run_id,))
            if not rows:
                raise HTTPException(status_code=404, detail="run_not_found")
            audit = _rows(con, "SELECT seq, tool, args_json, ok, error, result_bytes, result_sha256, at FROM ai_tool_audit"
                               " WHERE run_id=? ORDER BY seq", (run_id,))
            return {**rows[0], "audit": audit}

    @app.get("/api/coach/daily/latest", dependencies=read_auth)
    def daily_latest() -> dict[str, Any]:
        with closing(connect()) as con:
            rows = _rows(con, "SELECT id, report_date, model_name AS model, content, created_at FROM ai_reports"
                              " WHERE report_type='coach_daily' ORDER BY id DESC LIMIT 1")
            if not rows:
                raise HTTPException(status_code=404, detail="no_daily_report")
            return rows[0]

    @app.get("/api/knowledge/annotations", dependencies=read_auth)
    def annotations(days: int = Query(365, ge=1, le=3660), include_retracted: bool = False) -> dict[str, Any]:
        cutoff = (date.today() - timedelta(days=days)).isoformat()
        with closing(connect()) as con:
            return {"items": _rows(con, "SELECT id, date_start, date_end, kind, text, evidence, author, run_id, status,"
                                        " created_at, retracted_at FROM knowledge_annotations WHERE date_end >= ?"
                                        " AND (status='active' OR ?) ORDER BY date_start", (cutoff, int(include_retracted)))}

    @app.post("/api/knowledge/annotations", dependencies=read_auth)
    def add_annotation(body: Annotation) -> dict[str, Any]:
        end = body.date_end or body.date_start
        if end < body.date_start:
            raise HTTPException(status_code=422, detail="date_end_before_date_start")
        with closing(connect()) as con, con:
            cur = con.execute("INSERT INTO knowledge_annotations(date_start, date_end, kind, text, author) VALUES (?,?,?,?,?)",
                              (body.date_start.isoformat(), end.isoformat(), body.kind, body.text.strip(), "user"))
            return {"id": cur.lastrowid}

    @app.post("/api/knowledge/annotations/{annotation_id}/retract", dependencies=read_auth)
    def retract(annotation_id: int) -> dict[str, Any]:
        with closing(connect()) as con, con:
            cur = con.execute("UPDATE knowledge_annotations SET status='retracted', retracted_at=CURRENT_TIMESTAMP"
                              " WHERE id=? AND status='active'", (annotation_id,))
            if cur.rowcount == 0:
                raise HTTPException(status_code=404, detail="annotation_not_found_or_retracted")
            return {"id": annotation_id, "status": "retracted"}

    @app.get("/api/knowledge/profile", dependencies=read_auth)
    def profile() -> dict[str, Any]:
        with closing(connect()) as con:
            return {"profile": current_profile(con)}

    @app.post("/api/knowledge/profile", dependencies=read_auth)
    def set_profile(body: ProfileEntry) -> dict[str, Any]:
        with closing(connect()) as con, con:
            cur = con.execute("INSERT INTO athlete_profile(key, value, reason, author) VALUES (?,?,?,?)",
                              (body.key, body.value.strip(), "user_entry", "user"))
            return {"id": cur.lastrowid}

    @app.get("/api/knowledge/insights", dependencies=read_auth)
    def insights(limit: int = Query(50, ge=1, le=500)) -> dict[str, Any]:
        with closing(connect()) as con:
            return {"items": _rows(con, "SELECT id, topic, text, evidence, run_id, status, created_at FROM knowledge_insights"
                                        " WHERE status='active' ORDER BY id DESC LIMIT ?", (limit,))}

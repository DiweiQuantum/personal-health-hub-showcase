"""L3 knowledge layer storage.

L3 is the only layer the AI may write, and it writes only through the whitelisted tools
in tools.py. L0-L2 are never modified from here. The user can also add or retract
annotations through the API (author = 'user'). Nothing is ever hard-deleted: retracting
an annotation or superseding a profile entry keeps the old row.

  knowledge_annotations  dated events (illness, injury, travel, ...) that explain the data
  athlete_profile        long-term facts (goals, availability, constraints); newest row per key wins
  knowledge_insights     durable findings the AI derived from the data, with their evidence
  ai_runs                one row per agent run (question, model, budget used, outcome)
  ai_tool_audit          one row per tool call: tool, arguments, ok/error, result size and hash
  ai_threads / ai_messages  chat conversations: the user's messages and the AI's final answers (no tool data);
                         threads are archived, never deleted
"""
from __future__ import annotations

import sqlite3

ANNOTATION_KINDS = ("illness", "injury", "travel", "life_stress", "sleep_disruption", "equipment",
                    "race", "training_camp", "rest", "nutrition", "note")
PROFILE_KEYS = ("goal", "target_event", "availability", "constraints", "preferences", "training_background",
                "health_context_user_stated", "notes")

DDL = """
CREATE TABLE IF NOT EXISTS knowledge_annotations(
  id INTEGER PRIMARY KEY, date_start TEXT NOT NULL, date_end TEXT NOT NULL, kind TEXT NOT NULL, text TEXT NOT NULL,
  evidence TEXT, author TEXT NOT NULL CHECK(author IN ('ai','user')), run_id INTEGER,
  status TEXT NOT NULL DEFAULT 'active' CHECK(status IN ('active','retracted')),
  created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP, retracted_at TEXT);
CREATE INDEX IF NOT EXISTS knowledge_annotations_dates ON knowledge_annotations(date_start, date_end);
CREATE TABLE IF NOT EXISTS athlete_profile(
  id INTEGER PRIMARY KEY, key TEXT NOT NULL, value TEXT NOT NULL, reason TEXT,
  author TEXT NOT NULL CHECK(author IN ('ai','user')), run_id INTEGER,
  created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP);
CREATE TABLE IF NOT EXISTS knowledge_insights(
  id INTEGER PRIMARY KEY, topic TEXT NOT NULL, text TEXT NOT NULL, evidence TEXT NOT NULL, run_id INTEGER,
  status TEXT NOT NULL DEFAULT 'active' CHECK(status IN ('active','retracted')),
  created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP);
CREATE TABLE IF NOT EXISTS ai_runs(
  id INTEGER PRIMARY KEY, kind TEXT NOT NULL, question TEXT, status TEXT NOT NULL, model TEXT, provider_host TEXT,
  prompt_version TEXT NOT NULL, tool_calls INTEGER NOT NULL DEFAULT 0, writes INTEGER NOT NULL DEFAULT 0,
  rounds INTEGER NOT NULL DEFAULT 0, error TEXT, report_id INTEGER,
  started_at TEXT NOT NULL, finished_at TEXT);
CREATE TABLE IF NOT EXISTS ai_tool_audit(
  id INTEGER PRIMARY KEY, run_id INTEGER NOT NULL, seq INTEGER NOT NULL, tool TEXT NOT NULL, args_json TEXT NOT NULL,
  ok INTEGER NOT NULL, error TEXT, result_bytes INTEGER NOT NULL, result_sha256 TEXT NOT NULL,
  at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP);
CREATE INDEX IF NOT EXISTS ai_tool_audit_run ON ai_tool_audit(run_id, seq);
CREATE TABLE IF NOT EXISTS ai_threads(
  id INTEGER PRIMARY KEY, title TEXT NOT NULL,
  status TEXT NOT NULL DEFAULT 'active' CHECK(status IN ('active','archived')),
  created_at TEXT NOT NULL, updated_at TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS ai_messages(
  id INTEGER PRIMARY KEY, thread_id INTEGER NOT NULL, role TEXT NOT NULL CHECK(role IN ('user','assistant')),
  content TEXT NOT NULL, run_id INTEGER, created_at TEXT NOT NULL);
CREATE INDEX IF NOT EXISTS ai_messages_thread ON ai_messages(thread_id, id);
"""


def ensure_tables(connection: sqlite3.Connection) -> None:
    for statement in DDL.strip().split(";"):
        if statement.strip():
            connection.execute(statement)
    # additive columns (2026-11-22): token usage reported by the provider, summed over rounds
    existing = {r[1] for r in connection.execute("PRAGMA table_info(ai_runs)")}
    for column in ("prompt_tokens", "completion_tokens"):
        if column not in existing:
            connection.execute(f"ALTER TABLE ai_runs ADD COLUMN {column} INTEGER")
    # 2026-11-23: chat threads (ai_threads / ai_messages); a run belongs to at most one thread
    if "thread_id" not in existing:
        connection.execute("ALTER TABLE ai_runs ADD COLUMN thread_id INTEGER")
    connection.commit()


def current_profile(connection: sqlite3.Connection) -> dict[str, dict]:
    out: dict[str, dict] = {}
    for key, value, reason, author, created in connection.execute(
            "SELECT key, value, reason, author, created_at FROM athlete_profile ORDER BY id"):
        out[key] = {"value": value, "reason": reason, "author": author, "updated_at": created}
    return out

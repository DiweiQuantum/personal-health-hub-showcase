"""AI coach endpoints (read token).

GET  /api/coach/context   exactly what would be sent to the LLM (aggregate-only), for review
GET  /api/coach/config    whether the coach is configured (no secrets)
POST /api/coach/report    generate and store a report; 503 until configured and consented
GET  /api/coach/reports   latest stored reports
"""
from __future__ import annotations

import os
import sqlite3
import json
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any, Literal

from fastapi import FastAPI, HTTPException, Query
from pydantic import BaseModel, ConfigDict

from ..checkin import today_hkt
from .context import CONTEXT_VERSION, build_context
from .training import TRAINING_CONTRACT_VERSION, training_settings, training_snapshot
from .service import CoachNotConfigured, config_status, generate_report


def default_config_path() -> Path:
    return Path(os.environ.get("PERSONAL_HEALTH_HUB_COACH_CONFIG",
                               "~/Library/Application Support/PersonalHealthHub/hub/secrets/ai-coach.json")).expanduser()


class TrainingSettingsUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")
    training_aggressiveness: Literal["conservative", "standard", "aggressive"]


def register_coach_routes(app: FastAPI, connection: sqlite3.Connection, read_auth: list) -> None:

    @app.get("/api/coach/training-settings", dependencies=read_auth)
    def get_training_settings() -> dict[str, Any]:
        return training_settings(connection)

    @app.put("/api/coach/training-settings", dependencies=read_auth)
    def save_training_settings(body: TrainingSettingsUpdate) -> dict[str, Any]:
        with connection:
            connection.execute(
                "INSERT INTO athlete_settings_history(setting_name,value_json,unit,effective_from,effective_to,source_system,source_record_id) "
                "VALUES (?,?,?,?,?,?,?)", ("training_aggressiveness", json.dumps(body.training_aggressiveness), None,
                                             datetime.now(timezone.utc).isoformat(),
                                             None, "phh_user", "coach-training-settings"))
        # The persisted value is returned from the database, not from the request.
        return training_settings(connection)

    @app.get("/api/coach/training-advice", dependencies=read_auth)
    def training_advice(date_local: str | None = Query(None, alias="date"),
                        mode: Literal["summary"] | None = None) -> dict[str, Any]:
        today = today_hkt()
        if date_local is not None:
            try:
                requested = date.fromisoformat(date_local)
                if requested.isoformat() != date_local or requested > today or requested.year < 1900:
                    raise ValueError
            except ValueError:
                raise HTTPException(status_code=422, detail="expected a non-future Hong Kong date (YYYY-MM-DD)") from None
            today = requested
        settings, _, result = training_snapshot(connection, today)
        envelope = {"contract_version": TRAINING_CONTRACT_VERSION, "settings": settings,
                    "advice": result, "context_version": CONTEXT_VERSION,
                    "note": "候选规则未验证；按进取档周目标安排，刹车条件优先。"}
        # Preserve the original envelope; the web summary consumes the same decision flat.
        return {**envelope, **result} if mode == "summary" else envelope

    @app.get("/api/coach/context", dependencies=read_auth)
    def coach_context() -> dict[str, Any]:
        return build_context(connection)

    @app.get("/api/coach/config", dependencies=read_auth)
    def coach_config() -> dict[str, Any]:
        return config_status(default_config_path())

    @app.post("/api/coach/report", dependencies=read_auth)
    def coach_report() -> dict[str, Any]:
        try:
            return generate_report(connection, default_config_path())
        except CoachNotConfigured as exc:
            raise HTTPException(status_code=503, detail=f"coach_not_configured:{exc}") from None
        except RuntimeError as exc:
            raise HTTPException(status_code=502, detail=str(exc)[:80]) from None

    @app.get("/api/coach/reports", dependencies=read_auth)
    def coach_reports(limit: int = Query(5, ge=1, le=50),
                      type: str = Query("coach_daily", pattern="^(coach_daily|coach_answer|all)$")) -> dict[str, Any]:
        """type: coach_daily (default, morning recommendations), coach_answer (Q&A), all."""
        types = ("coach_daily", "coach_answer") if type == "all" else (type,)
        marks = ",".join("?" * len(types))
        has_runs = connection.execute("SELECT 1 FROM sqlite_master WHERE name='ai_runs'").fetchone()
        question = "u.question, u.id" if has_runs else "NULL, NULL"
        join = " LEFT JOIN ai_runs u ON u.report_id = r.id" if has_runs else ""
        rows = connection.execute(
            f"SELECT r.id, r.report_date, r.model_name, r.uncertainty, r.content, r.created_at, r.report_type, {question}"
            f" FROM ai_reports r{join} WHERE r.report_type IN ({marks})"
            " ORDER BY r.id DESC LIMIT ?", (*types, limit)).fetchall()
        out = {"items": [{"id": r[0], "report_date": r[1], "model": r[2], "uncertainty": r[3], "content": r[4],
                           "created_at": r[5], "type": r[6], "question": r[7] if r[6] == "coach_answer" else None}
                          for r in rows]}
        if has_runs:  # which tools each answer used (names only), for the web UI
            for item, r in zip(out["items"], rows):
                item["tools"] = [t for (t,) in connection.execute(
                    "SELECT tool FROM ai_tool_audit WHERE run_id=? AND ok=1 ORDER BY seq", (r[8],))] if r[8] else []
        return out

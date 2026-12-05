"""Training drafts: generate, confirm-and-push, withdraw. Not wired into main.py yet (integration step)."""
from __future__ import annotations

import sqlite3
from typing import Callable

from fastapi import FastAPI, HTTPException
from pydantic import BaseModel, ConfigDict, Field

from ..checkin import today_hkt
from ..intervals import IntervalsError
from ..intervals_calendar import calendar_from_environment
from .training_plan import drafts, last_summary, push_plan, save_drafts, withdraw

DAY = r"^\d{4}-\d{2}-\d{2}$"


class Push(BaseModel):
    model_config = ConfigDict(extra="forbid")
    date: str = Field(pattern=DAY)
    content_hash: str = Field(min_length=16, max_length=16)


class Withdraw(BaseModel):
    model_config = ConfigDict(extra="forbid")
    date: str = Field(pattern=DAY)


def register_training_plan_routes(app: FastAPI, connection: sqlite3.Connection, read_auth: list,
                                  client_factory: Callable = calendar_from_environment, write_auth: list = []) -> None:
    def calendar():
        client = client_factory()
        if client is None:
            raise HTTPException(status_code=503, detail="calendar_push_not_configured")
        return client

    def run(action):
        try:
            return action()
        except ValueError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from None
        except IntervalsError as exc:
            raise HTTPException(status_code=502, detail=f"intervals_{exc.category}") from None

    @app.get("/api/training-plan", dependencies=read_auth)
    def get_plan():
        today = today_hkt()
        return {"drafts": drafts(connection, today), "summary": last_summary(connection, today)}

    @app.post("/api/training-plan/generate", dependencies=read_auth)
    def generate():
        return save_drafts(connection, today_hkt())

    @app.post("/api/training-plan/push", dependencies=[*read_auth, *write_auth])
    def push(body: Push):
        client = calendar()
        return run(lambda: push_plan(connection, client, body.date, body.content_hash, today_hkt()))

    @app.post("/api/training-plan/withdraw", dependencies=[*read_auth, *write_auth])
    def remove(body: Withdraw):
        client = calendar()
        return run(lambda: withdraw(connection, client, body.date))

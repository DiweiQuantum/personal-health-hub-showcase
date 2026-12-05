"""Bedtime suggestion and its reminder settings. Not wired into main.py yet (integration step)."""
from __future__ import annotations

import sqlite3

from fastapi import FastAPI
from pydantic import BaseModel, ConfigDict, Field, StrictBool

from ..checkin import today_hkt
from .bedtime import save_settings, settings, suggest


class BedtimeSettings(BaseModel):
    model_config = ConfigDict(extra="forbid")
    enabled: StrictBool
    time: str = Field(pattern=r"^([01]\d|2[0-3]):[0-5]\d$")


def register_bedtime_routes(app: FastAPI, connection: sqlite3.Connection, read_auth: list) -> None:
    @app.get("/api/sleep/bedtime", dependencies=read_auth)
    def bedtime():
        return {**suggest(connection, today_hkt()), "settings": settings(connection)}

    @app.put("/api/sleep/bedtime-settings", dependencies=read_auth)
    def update(body: BedtimeSettings):
        return save_settings(connection, body.enabled, body.time)

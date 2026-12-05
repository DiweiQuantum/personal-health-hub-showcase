"""GET /api/analytics/hrv-beats: our nightly HRV from raw heartbeat series and its agreement with Apple's SDNN."""
from __future__ import annotations

import sqlite3

from fastapi import FastAPI, Query

from . import hrv_beats


def register_hrv_beats_routes(app: FastAPI, connection: sqlite3.Connection, read_auth: list) -> None:
    @app.get("/api/analytics/hrv-beats", dependencies=read_auth)
    def beats(days: int = Query(30, ge=7, le=180)):
        return hrv_beats.summary(connection, days)

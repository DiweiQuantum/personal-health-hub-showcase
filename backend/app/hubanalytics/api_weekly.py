"""Weekly review history (read only). Not wired into main.py yet (integration step)."""
from __future__ import annotations

import sqlite3

from fastapi import FastAPI, Query

from .weekly_review import read_reviews


def register_weekly_routes(app: FastAPI, reader: sqlite3.Connection, read_auth: list) -> None:
    @app.get("/api/reviews/weekly", dependencies=read_auth)
    def weekly_reviews(limit: int = Query(12, ge=1, le=104)):
        return {"items": read_reviews(reader, limit)}

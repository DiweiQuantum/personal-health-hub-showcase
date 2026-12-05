"""Read-only endpoints for ride fueling and body alerts. Not wired into main.py yet (integration step)."""
from __future__ import annotations

import sqlite3
from pathlib import Path
from typing import Any

from fastapi import FastAPI, HTTPException, Query

from ..checkin import today_hkt
from .alerts import read_alerts
from .fueling import default_meals_path, fueling_summary, ride_glucose


def register_fueling_alert_routes(app: FastAPI, reader: sqlite3.Connection, read_auth: list,
                                  meals_path: Path | None = None) -> None:
    meals = meals_path or default_meals_path()

    @app.get("/api/rides/{activity_id}/glucose", dependencies=read_auth)
    def ride_glucose_route(activity_id: int) -> dict[str, Any]:
        got = ride_glucose(reader, activity_id, meals)
        if got is None:
            raise HTTPException(status_code=404, detail="ride_not_found")
        return got

    @app.get("/api/analytics/fueling", dependencies=read_auth)
    def fueling_route(days: int = Query(180, ge=1, le=730)) -> dict[str, Any]:
        return fueling_summary(reader, today_hkt(), days, meals)

    @app.get("/api/analytics/alerts", dependencies=read_auth)
    def alerts_route(days: int = Query(30, ge=1, le=365)) -> dict[str, Any]:
        got = read_alerts(reader, today_hkt(), days)
        if got is None:
            raise HTTPException(status_code=503, detail="alerts_not_computed")
        return got

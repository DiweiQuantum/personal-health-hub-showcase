"""Same-route temperature correction (read only). Not wired into main.py yet (integration step)."""
from __future__ import annotations

import sqlite3

from fastapi import FastAPI, HTTPException

from .temperature import route_temperatures


def register_temperature_routes(app: FastAPI, reader: sqlite3.Connection, read_auth: list) -> None:
    @app.get("/api/route-temperature/{route_id}", dependencies=read_auth)
    def temperatures(route_id: int):
        got = route_temperatures(reader, route_id)
        if got is None:
            raise HTTPException(status_code=404, detail="route_not_found")
        return got

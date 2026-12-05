"""Power-curve endpoints. Not wired into main.py yet (integration step)."""
from __future__ import annotations

import sqlite3
from typing import Any, Literal

from fastapi import FastAPI, HTTPException, Query
from pydantic import BaseModel, ConfigDict, Field, StrictInt

from ..checkin import today_hkt
from .power_curve import confirm_ftp, power_curve


class FtpConfirm(BaseModel):
    model_config = ConfigDict(extra="forbid")
    watts: StrictInt = Field(ge=50, le=600)


def register_power_routes(app: FastAPI, connection: sqlite3.Connection, read_auth: list, write_auth: list = []) -> None:
    @app.get("/api/analytics/power-curve", dependencies=read_auth)
    def power_curve_route(days: int = Query(90, ge=7, le=3660),
                          compare: Literal["last_year"] | None = None) -> dict[str, Any]:
        got = power_curve(connection, today_hkt(), days, compare)
        if got is None:
            raise HTTPException(status_code=503, detail="power_curve_not_computed")
        return got

    @app.post("/api/power/ftp-confirm", dependencies=[*read_auth, *write_auth])
    def confirm_route(body: FtpConfirm) -> dict[str, Any]:
        try:
            return confirm_ftp(connection, body.watts, today_hkt())
        except ValueError:
            raise HTTPException(status_code=409, detail="no_matching_suggestion") from None

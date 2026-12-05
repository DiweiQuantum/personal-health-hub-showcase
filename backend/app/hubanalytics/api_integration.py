"""Joins the algorithm candidates to the hub: candidate routes, Banister on the power curve, load status and the
user's confirmations. Confirmations need a signed-in user (write_auth); the read token alone cannot write them.
"""
from __future__ import annotations

import json
import sqlite3
from datetime import date, timedelta
from typing import Any

from fastapi import Depends, FastAPI, HTTPException
from pydantic import BaseModel, ConfigDict, Field, StrictInt

from ..candidate_routes import register_candidate_routes
from ..checkin import today_hkt
from .heart_zones import confirmed_zone_parameters
from .performance_fit import fit_banister, power_curve_points
from .power_curve import all_bests, current_ftp, zones
from .weekly_load import candidates_enabled

MAX_BACKDATE_DAYS = 1095
BANISTER_WINDOW_DAYS = 365


class FtpSet(BaseModel):
    model_config = ConfigDict(extra="forbid")
    watts: StrictInt = Field(ge=50, le=600)
    effective_from: date | None = None


def set_ftp(connection: sqlite3.Connection, watts: int, effective: date, today: date) -> dict[str, Any]:
    """The user's own FTP (for example after a test). Applies to activities from `effective` on."""
    if not today - timedelta(days=MAX_BACKDATE_DAYS) <= effective <= today:
        raise ValueError("effective_date_out_of_range")
    with connection:
        connection.execute(
            "INSERT INTO athlete_settings_history(setting_name,value_json,unit,effective_from,source_system,source_record_id)"
            " VALUES ('ftp_w',?,'W',?,'phh_user','manual-confirm')"
            " ON CONFLICT(setting_name,effective_from,source_system) DO UPDATE SET value_json=excluded.value_json,"
            " source_record_id=excluded.source_record_id", (json.dumps(watts), effective.isoformat()))
    return {"ftp": current_ftp(connection, today), "zones": zones(watts)}


def load_status(connection: sqlite3.Connection, today: date) -> dict[str, Any]:
    """Which load figures are in use. The legacy TRIMP CTL stays the one the plan reads."""
    ftp = current_ftp(connection, today)
    confirmed = bool(ftp and ftp["source"] == "hub_ftp_w")
    try:
        days, valid = connection.execute(
            "SELECT count(*), count(ctl_42) FROM derived_daily_load_candidate WHERE date_local>?",
            ((today - timedelta(days=365)).isoformat(),)).fetchone()
    except sqlite3.OperationalError:
        days = valid = 0
    state = "off" if not candidates_enabled() else "needs_ftp" if not confirmed else "available" if valid else "collecting"
    text = {"off": "功率负荷候选未开启，当前用心率负荷。", "needs_ftp": "确认 FTP 后启用功率负荷。目前仍用心率负荷的长期负荷（CTL）。",
            "collecting": "FTP 已确认，功率负荷还不能连续计算（历史活动缺评分或配对不足），继续用心率负荷。",
            "available": "功率负荷候选已可查看；训练计划仍按心率负荷。"}[state]
    return {"state": state, "text": text, "ftp": ftp, "ftp_confirmed": confirmed,
            "candidate_ctl_days": valid, "candidate_days": days}


def banister(connection: sqlite3.Connection, today: date) -> dict[str, Any]:
    """Individual fit on 5- and 20-minute bests from the power curve; needs a complete daily TSS series."""
    since = (today - timedelta(days=BANISTER_WINDOW_DAYS - 1)).isoformat()
    try:
        rows = connection.execute("SELECT date_local, load_by_sport_json FROM derived_daily_load_candidate"
                                  " WHERE date_local BETWEEN ? AND ? ORDER BY date_local", (since, today.isoformat())).fetchall()
    except sqlite3.OperationalError:
        rows = []
    loads, unscored = {}, 0
    for day, blob in rows:
        sports = json.loads(blob).values()
        missing = sum(s.get("unscored_sessions", 0) for s in sports)
        unscored += missing
        loads[date.fromisoformat(day)] = sum(s.get("tss_points") or 0 for s in sports)
    out: dict[str, Any] = {"evidence_level": "custom_unvalidated", "load_days": len(loads), "unscored_sessions": unscored,
                           "fits": {}, "status": "ok"}
    if not loads or unscored:
        return {**out, "status": "insufficient_load",
                "reason_text": "功率负荷不完整，暂时沿用 42/7 天模型。确认 FTP 并积累数据后再拟合。"}
    points = [{"date_local": d, "mmp_json": m} for d, _, m in (all_bests(connection) or []) if since <= d <= today.isoformat()]
    for duration in (300, 1200):
        out["fits"][str(duration)] = fit_banister(loads, power_curve_points(points, duration))
    return out


def register_integration_routes(app: FastAPI, connection: sqlite3.Connection, read_auth: list, *, write_auth: list) -> None:
    register_candidate_routes(app, connection, read_auth, write_auth=write_auth)

    @app.get("/api/analytics/load-status", dependencies=read_auth)
    def load_status_route():
        return load_status(connection, today_hkt())

    @app.get("/api/analytics/banister", dependencies=read_auth)
    def banister_route():
        return banister(connection, today_hkt())

    @app.get("/api/analytics/heart-zones/confirmed", dependencies=read_auth)
    def confirmed_zones():
        today = today_hkt()
        return {sport: confirmed_zone_parameters(connection, today, sport) for sport in ("cycling", "running")}

    @app.post("/api/power/ftp-set", dependencies=[*read_auth, *write_auth])
    def ftp_set(body: FtpSet):
        today = today_hkt()
        try:
            return set_ftp(connection, body.watts, body.effective_from or today, today)
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from None

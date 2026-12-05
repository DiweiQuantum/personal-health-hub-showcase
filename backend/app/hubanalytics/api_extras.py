"""One registration point for the fueling, alert, power, weekly, bedtime, temperature and plan endpoints."""
from __future__ import annotations

import sqlite3

from fastapi import FastAPI

from .api_bedtime import register_bedtime_routes
from .api_hrv_beats import register_hrv_beats_routes
from .api_fueling_alerts import register_fueling_alert_routes
from .api_integration import register_integration_routes
from .api_power import register_power_routes
from .api_temperature import register_temperature_routes
from .api_training_plan import register_training_plan_routes
from .api_weekly import register_weekly_routes


def register_extra_routes(app: FastAPI, connection: sqlite3.Connection, read_auth: list, *, write_auth: list) -> None:
    for register in (register_fueling_alert_routes, register_weekly_routes, register_bedtime_routes,
                     register_temperature_routes, register_hrv_beats_routes):
        register(app, connection, read_auth)
    register_power_routes(app, connection, read_auth, write_auth)
    register_training_plan_routes(app, connection, read_auth, write_auth=write_auth)
    register_integration_routes(app, connection, read_auth, write_auth=write_auth)

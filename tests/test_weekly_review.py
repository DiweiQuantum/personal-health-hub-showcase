import sqlite3
import sys
from datetime import date, timedelta
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.hubanalytics import weekly_review as W
from app.hubanalytics.api_weekly import register_weekly_routes

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import weekly_review as script  # noqa: E402

MONDAY = date(2026, 3, 23)


SETTINGS = ("CREATE TABLE athlete_settings_history(id INTEGER PRIMARY KEY, setting_name TEXT, value_json TEXT,"
            " effective_from TEXT, effective_to TEXT)")


def fill(con):
    con.execute(SETTINGS)
    con.execute("CREATE TABLE derived_daily_load(date_local TEXT, sessions INTEGER, trimp REAL, ctl REAL, atl REAL, tsb REAL)")
    con.execute("CREATE TABLE derived_daily_health(date_local TEXT, sleep_s REAL, resting_hr REAL, hrv_sdnn_ms REAL, sources_json TEXT)")
    con.execute("CREATE TABLE subjective_checkin(date_local TEXT, feel INTEGER)")
    for i in range(-29, 7):
        day = (MONDAY + timedelta(days=i)).isoformat()
        con.execute("INSERT INTO derived_daily_load VALUES (?,1,50,?,0,-3)", (day, 40 + .5 * i))
        con.execute("INSERT INTO derived_daily_health(date_local, sleep_s) VALUES (?,?)", (day, 3600 * (6 if i in (5, 6) else 8)))
    con.execute("INSERT INTO subjective_checkin VALUES (?,4)", (MONDAY.isoformat(),))
    con.commit()


def test_week_content_text_and_degraded_sections():
    con = sqlite3.connect(":memory:")
    fill(con)
    got = W.compose(con, MONDAY)
    assert got["training"]["ctl_change"] == 3.5 and got["training"]["sessions"] == 7
    assert got["training"]["vs_target"] == "below"                      # default mode targets 5-7
    assert (got["sleep"]["mean_h"], got["sleep"]["nights_meeting_need"]) == (7.4, 5)
    assert got["checkins"] == {"n": 1, "mean": 4.0}
    assert got["alerts"] is None and got["power_records"] is None and got["recovery"]["trend"] is None
    assert got["next_focus"]["date"] == "2026-03-30" and got["next_focus"]["plan"]
    text = W.render(got)
    assert got["next_focus"]["plan"] in text and "异常提醒：未计算" in text
    with pytest.raises(ValueError):
        W.compose(con, MONDAY + timedelta(days=1))


def test_empty_database_still_renders():
    con = sqlite3.connect(":memory:")
    con.execute(SETTINGS)
    text = W.render(W.compose(con, MONDAY))
    assert "无数据" in text


def test_print_once_and_history(tmp_path):
    path = tmp_path / "w.sqlite3"
    con = sqlite3.connect(path)
    fill(con)
    con.close()
    today = MONDAY + timedelta(days=7)
    assert W.last_full_week(today) == MONDAY and W.last_full_week(today + timedelta(days=6)) == MONDAY
    assert script.run(path, today, dry_run=True).startswith("每周回顾")
    assert script.run(path, today).startswith("每周回顾")
    assert script.run(path, today) == ""
    app = FastAPI()
    register_weekly_routes(app, sqlite3.connect(path, check_same_thread=False), [])
    items = TestClient(app).get("/api/reviews/weekly").json()["items"]
    assert len(items) == 1 and items[0]["week_start"] == MONDAY.isoformat()

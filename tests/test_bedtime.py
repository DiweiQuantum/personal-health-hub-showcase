import sqlite3
from datetime import date, datetime, timedelta, timezone

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.hubanalytics import bedtime as B
from app.hubanalytics.api_bedtime import register_bedtime_routes

D = date(2026, 3, 31)
EVENING = datetime(2026, 3, 31, 13, 30, tzinfo=timezone.utc)     # 21:30 HKT


def db(recent_h=8.0, wake=420, days=36):
    con = sqlite3.connect(":memory:", check_same_thread=False)
    con.execute("CREATE TABLE derived_daily_health(date_local TEXT, sleep_s REAL, sleep_offset_min REAL, sleep_onset_min REAL)")
    con.execute("CREATE TABLE calendar_events(event_type TEXT, start_time_utc TEXT)")
    con.execute("CREATE TABLE athlete_settings_history(id INTEGER PRIMARY KEY, setting_name TEXT, value_json TEXT,"
                " effective_from TEXT, source_system TEXT, source_record_id TEXT)")
    for i in range(days):
        hours = recent_h if i < 3 else 8.0
        con.execute("INSERT INTO derived_daily_health(date_local,sleep_s,sleep_offset_min) VALUES (?,?,?)",
                    ((D - timedelta(days=i)).isoformat(), hours * 3600, wake))
    con.commit()
    return con


def test_no_debt_no_hard_day_is_quiet():
    got = B.suggest(db(), D)
    assert (got["need_h"], got["debt_min"], got["usual_wake"]) == (8.0, 0, "07:00")
    assert got["bedtime"] == "22:45" and not got["should_push"]
    assert B.pending_push(db(), EVENING) == ""


def test_debt_moves_bedtime_and_pushes_once():
    con = db(recent_h=6.0)
    got = B.suggest(con, D)
    assert got["debt_min"] == 360 and got["catch_up_min"] == 45
    assert got["bedtime"] == "22:00" and got["should_push"]
    assert B.pending_push(con, EVENING - timedelta(minutes=31)) == ""          # before 21:00
    text = B.pending_push(con, EVENING)
    assert "22:00" in text and "少睡约 6.0 小时" in text and "目标睡 8.8 小时" in text
    assert B.pending_push(con, EVENING + timedelta(minutes=30)) == ""


def test_hard_day_tomorrow_pushes_without_debt():
    con = db()
    con.execute("INSERT INTO calendar_events VALUES ('race','2026-04-01T00:00:00+00:00')")
    got = B.suggest(con, D)
    assert got["heavy_tomorrow"] and got["should_push"] and "明天有强度课" in B.message(got)


def test_switch_off_and_custom_time():
    con = db(recent_h=6.0)
    app = FastAPI()
    register_bedtime_routes(app, con, [])
    client = TestClient(app)
    assert client.get("/api/sleep/bedtime").json()["settings"] == {"enabled": True, "time": "21:00"}
    assert client.put("/api/sleep/bedtime-settings", json={"enabled": False, "time": "21:30"}).status_code == 200
    assert B.pending_push(con, EVENING) == ""
    assert client.put("/api/sleep/bedtime-settings", json={"enabled": True, "time": "25:00"}).status_code == 422
    B.save_settings(con, True, "22:00")
    assert B.pending_push(con, EVENING) == "" and B.pending_push(con, EVENING + timedelta(minutes=30))


def test_wake_after_late_night_and_missing_history():
    assert B.suggest(db(wake=600), D)["bedtime"] == "01:45"
    got = B.suggest(db(days=5), D)
    assert got["bedtime"] is None and got["reason"] == "insufficient_sleep_history" and not got["should_push"]


def test_coach_rules_decide_before_the_calendar():
    con = db()
    con.execute("INSERT INTO calendar_events VALUES ('race','2026-04-01T00:00:00+00:00')")

    def rules(decision):
        return lambda connection, day: ({}, {}, {"status": "x", "decision": decision})

    assert B.suggest(con, D, rules("hold"))["heavy_tomorrow"]
    for decision in ("rest", "recovery"):
        got = B.suggest(con, D, rules(decision))
        assert not got["heavy_tomorrow"] and got["coach"]["decision"] == decision
    assert not B.suggest(db(), D, rules("hold"))["heavy_tomorrow"]


def evenings(con, first, n):
    return [i for i in range(n) if B.pending_push(con, EVENING + timedelta(days=first + i))]


def test_weekly_cap():
    con = db(recent_h=8.0)
    for i in range(1, 15):                                    # short nights from 31 March on
        con.execute("INSERT INTO derived_daily_health(date_local,sleep_s,sleep_offset_min) VALUES (?,?,420)",
                    ((D + timedelta(days=i)).isoformat(), 5 * 3600))
    con.execute("UPDATE derived_daily_health SET sleep_s=? WHERE date_local>?", (5 * 3600, "2026-03-27"))
    # Mon 6 April .. Sun 12 April
    assert evenings(con, 6, 7) == [0, 1, 2]


def test_two_on_time_nights_pause_one_evening():
    con = db(recent_h=6.0)
    con.execute("INSERT INTO derived_daily_health(date_local,sleep_s,sleep_offset_min) VALUES ('2026-04-01',21600,420)")
    con.execute("UPDATE derived_daily_health SET sleep_onset_min=-120 WHERE date_local IN ('2026-03-30','2026-03-31','2026-04-01')")
    assert B.on_time(con, D) and B.on_time(con, D - timedelta(days=1))
    assert B.pending_push(con, EVENING) == ""                  # paused
    assert B.pending_push(con, EVENING) == ""                  # stays paused the same evening
    assert B.pending_push(con, EVENING + timedelta(days=1))    # only one night
    late = db(recent_h=6.0)
    late.execute("UPDATE derived_daily_health SET sleep_onset_min=90")
    assert not B.on_time(late, D) and B.pending_push(late, EVENING)


def test_a_planned_hard_session_marks_tomorrow_heavy():
    con = db()
    con.execute("CREATE TABLE training_plan_drafts(date_local TEXT, content_json TEXT, status TEXT)")
    con.execute("INSERT INTO training_plan_drafts VALUES ('2026-04-01','{\"kind\": \"hard\"}','draft')")
    assert B.suggest(con, D, lambda c, d: ({}, {}, {"status": "planned", "decision": "train"}))["heavy_tomorrow"]


def test_a_failed_delivery_leaves_the_reminder_unsent():
    con = db(recent_h=6.0)

    def broken(text):
        raise OSError("disk full")

    with pytest.raises(OSError):
        B.pending_push(con, EVENING, broken)
    got = []
    assert B.pending_push(con, EVENING, got.append) == got[0]

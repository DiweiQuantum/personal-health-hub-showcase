import json
import sqlite3
from datetime import date, datetime, timedelta, timezone

import pytest
from fastapi import Depends, FastAPI, HTTPException
from fastapi.testclient import TestClient

from app.hubanalytics import fueling as F
from app.hubanalytics.api_fueling_alerts import register_fueling_alert_routes

START = datetime(2026, 3, 10, 0, 0, tzinfo=timezone.utc)


def db(rides=1, gap=False):
    con = sqlite3.connect(":memory:", check_same_thread=False)
    con.execute("CREATE TABLE cgm_readings(source_system TEXT, t REAL, mg_dl REAL, device TEXT)")
    con.execute("CREATE TABLE derived_session_features(activity_id INTEGER, group_id INTEGER, date_local TEXT,"
                " start_time_utc TEXT, sport TEXT, duration_s REAL, avg_power_w REAL, np_w REAL, trimp_banister REAL,"
                " intensity_factor REAL, avg_hr REAL, avg_hr_stream REAL, stream_activity_id INTEGER)")
    con.execute("CREATE TABLE activity_streams(id INTEGER PRIMARY KEY, activity_id INTEGER, stream_name TEXT,"
                " time_basis TEXT, values_json TEXT)")
    for n in range(rides):
        start = START + timedelta(days=n)
        con.execute("INSERT INTO derived_session_features VALUES (?,?,?,?,'ride',6000,180,190,120,0.72,140,NULL,?)",
                    (n + 1, n + 1, start.date().isoformat(), start.isoformat(), 1 if n == 0 else None))
        # 120 mg/dL before; falls 1 mg/dL per minute from minute 20 to a 60 floor; rebounds to 160 after
        for minute in range(-60, 221, 5):
            if gap and 10 < minute < 90:
                continue
            value = 120 if minute <= 20 else max(60, 140 - minute) if minute <= 100 else 160 if minute == 130 else 100
            con.execute("INSERT INTO cgm_readings VALUES ('nightscout',?,?,'s')",
                        (start.timestamp() + minute * 60, value))
    times = [(START + timedelta(seconds=s)).isoformat() for s in range(120)]
    con.execute("INSERT INTO activity_streams VALUES (1,1,'timestamp','utc_timestamp',?)", (json.dumps(times),))
    con.execute("INSERT INTO activity_streams VALUES (2,1,'power','aligned_to_timestamp',?)",
                (json.dumps([100] * 60 + [200] * 60),))
    # one old reading, so the test rides are not inside a sensor's first 24 h
    for minute in range(-4000, -60, 5):
        con.execute("INSERT INTO cgm_readings VALUES ('nightscout',?,110,'s')", (START.timestamp() + minute * 60,))
    for n in range(1, rides):
        for minute in range(225, 1440 - 60, 5):
            con.execute("INSERT INTO cgm_readings VALUES ('nightscout',?,110,'s')",
                        (START.timestamp() + (n - 1) * 86400 + minute * 60,))
    con.commit()
    return con


def test_alignment_metrics_and_power():
    got = F.ride_glucose(db(), 1)
    ride = got["ride"]
    assert got["glucose"][0]["minute"] == -60 and got["glucose"][-1]["minute"] == 220
    assert ride["covered"] and not ride["sensor_start"]
    assert (ride["pre_value"], ride["during_min"], ride["during_min_minute"]) == (120, 60, 80)
    assert ride["onset_minute"] == 40                    # 140 - 40 = 100 = pre - 20
    assert ride["fall_rate"] == pytest.approx(1.0)
    # below 70.3 from minute 70 to the ride end (100); each reading covers 5 min
    assert ride["low_minutes"] == 30 and ride["post_low_minutes"] == 5    # last in-ride reading runs 5 min past the end
    assert (ride["rebound_peak"], ride["rebound_peak_minute_after"]) == (160, 30)
    assert got["power"] == [{"minute": 0, "watts": 100}, {"minute": 1, "watts": 200}]
    assert (ride["duration_group"], ride["intensity_group"]) == ("over_90", "moderate")
    assert ride["fasting"]["state"] == "unknown"
    assert F.ride_glucose(db(), 99) is None


def test_gap_is_not_covered():
    ride = F.ride_glucose(db(gap=True), 1)["ride"]
    assert not ride["covered"]
    assert ride["during_min"] is None and ride["low_minutes"] is None
    assert ride["pre_value"] == 120


def test_low_time_is_capped_across_a_gap():
    points = [(0, 100), (5, 60), (60, 100), (65, 100)]
    assert F.ride_metrics(points, 20, 5)["low_minutes"] is None   # too few readings
    points = [(0, 100), (2, 100), (5, 60), (18, 100), (19, 100)]
    assert F.ride_metrics(points, 20, 5)["low_minutes"] == 5


@pytest.mark.parametrize("rides,assessed", [(4, False), (5, True)])
def test_small_groups_are_listed_not_assessed(rides, assessed):
    got = F.fueling_summary(db(rides), date(2026, 3, 20), 30)
    assert got["rides_covered"] == rides
    group, = got["groups"]
    assert group["n"] == rides and group["assessed"] is assessed
    assert ("carbs" in group) is assessed
    if assessed:
        assert group["median_onset_minute"] == 40 and group["rides_with_low"] == 5
        assert group["carbs"]["g_per_hour"] == [30, 60] and group["carbs"]["lean"] is None
        assert group["carbs"]["driven_by_glucose"] is False


def test_meals_decide_fasting(tmp_path):
    path = tmp_path / "meals.jsonl"
    path.write_text("\n".join([
        json.dumps({"date": "2026-03-10", "time_local": "07:00", "meal_type": "breakfast"}),
        json.dumps({"date": "2026-03-10", "time_local": None, "meal_type": "lunch"}),
        json.dumps({"date": "2026-03-10", "time_local": "07:59", "meal_type": "drink"}), "not json"]))
    meals = F.load_meals(path)                           # ride starts 08:00 HKT
    assert len(meals) == 1
    start = START.timestamp()
    assert F.fasting_state(start, meals) == {"state": "fed", "hours_since_meal": 1.0}
    assert F.fasting_state(start + 9 * 3600, meals)["state"] == "fasted"
    assert F.fasting_state(start + 30 * 3600, meals)["state"] == "unknown"
    assert F.load_meals(tmp_path / "missing") == [] and F.load_meals(None) == []


def test_routes_require_auth_and_do_not_write():
    con = db()

    def deny():
        raise HTTPException(401)

    closed = FastAPI()
    register_fueling_alert_routes(closed, con, [Depends(deny)])
    for url in ("/api/rides/1/glucose", "/api/analytics/fueling", "/api/analytics/alerts"):
        assert TestClient(closed).get(url).status_code == 401
    app = FastAPI()
    register_fueling_alert_routes(app, con, [])
    client = TestClient(app)
    before = con.total_changes
    assert client.get("/api/rides/1/glucose").json()["ride"]["during_min"] == 60
    assert client.get("/api/analytics/fueling").status_code == 200
    assert client.get("/api/analytics/alerts").status_code == 503
    assert con.total_changes == before


def test_guidance_never_depends_on_glucose():
    """Guard: a normal (or any) glucose reading may not reduce or remove the carbohydrate guidance."""
    import inspect
    assert list(inspect.signature(F.fueling_guidance).parameters) == ["minutes", "intensity_factor"]
    low, normal = db(), db()
    normal.execute("UPDATE cgm_readings SET mg_dl=130")
    a, b = F.ride_glucose(low, 1), F.ride_glucose(normal, 1)
    assert a["ride"]["low_minutes"] > 0 == b["ride"]["low_minutes"]
    assert a["ride"]["carb_guidance"] == b["ride"]["carb_guidance"]
    assert b["ride"]["carb_guidance"]["g_per_hour"] == [30, 60]
    assert a["notice"] == b["notice"] == F.FIXED_NOTICE
    assert F.fueling_summary(normal, date(2026, 3, 20), 30)["notice"] == F.FIXED_NOTICE


def test_guidance_ranges():
    assert F.fueling_guidance(74)["g_per_hour"] == [0, 0]
    assert F.fueling_guidance(75)["g_per_hour"] == [30, 60]
    assert F.fueling_guidance(150, .8) == {"g_per_hour": [60, 90], "lean": "upper_half", "glucose_plus_fructose": True,
                                           "basis": "general_duration_intensity_guideline", "driven_by_glucose": False}


def test_intake_comparison(tmp_path):
    assert F.ride_glucose(db(), 1)["ride"]["intake"]["prompt"] == F.LOG_PROMPT
    path = tmp_path / "meals.jsonl"                       # ride 08:00-09:40 HKT
    path.write_text("\n".join([
        json.dumps({"date": "2026-03-10", "time_local": "08:30", "meal_type": "snack", "carbs_g": 20}),
        json.dumps({"date": "2026-03-10", "time_local": "09:00", "meal_type": "drink", "carbs_g_lower": 10,
                    "carbs_g_upper": 20}),
        json.dumps({"date": "2026-03-10", "time_local": "12:00", "meal_type": "lunch", "carbs_g": 80})]))
    intake = F.ride_glucose(db(), 1, path)["ride"]["intake"]
    assert (intake["recorded"], intake["g_per_hour"], intake["vs_guidance"]) == (True, 21, "below")


def test_power_fade_with_normal_glucose_and_evening():
    con = db()
    times = [(START + timedelta(seconds=s)).isoformat() for s in range(6000)]
    con.execute("UPDATE activity_streams SET values_json=? WHERE id=1", (json.dumps(times),))
    con.execute("UPDATE activity_streams SET values_json=? WHERE id=2", (json.dumps([200] * 3000 + [160] * 3000),))
    ride = F.ride_glucose(con, 1)["ride"]
    assert ride["second_half_power_pct"] == -20.0 and ride["faded_with_normal_glucose"] is None  # it went low
    con.execute("UPDATE cgm_readings SET mg_dl=110")
    assert F.ride_glucose(con, 1)["ride"]["faded_with_normal_glucose"] is True
    for minute in range(600, 660, 5):                     # 18:00 HKT onwards
        con.execute("INSERT INTO cgm_readings VALUES ('nightscout',?,?,'s')",
                    (START.timestamp() + minute * 60, 100 if minute % 10 else 140))
    assert F.ride_glucose(con, 1)["ride"]["evening"]["max"] == 140
    assert F.fueling_summary(con, date(2026, 3, 20), 30)["rides"][0]["evening"]["max"] == 140

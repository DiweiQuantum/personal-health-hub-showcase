import json
import sqlite3
from datetime import date, datetime, timedelta, timezone

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.hubanalytics import power_curve as P
from app.hubanalytics.api_power import register_power_routes
from app.hubanalytics.l2 import ftp_on

D = date(2026, 3, 31)


def db(watts_by_day):
    con = sqlite3.connect(":memory:", check_same_thread=False)
    con.execute("CREATE TABLE derived_session_features(activity_id INTEGER, date_local TEXT, sport TEXT, power_s INTEGER,"
                " stream_activity_id INTEGER, input_fingerprint TEXT)")
    con.execute("CREATE TABLE activity_streams(id INTEGER PRIMARY KEY, activity_id INTEGER, stream_name TEXT,"
                " time_basis TEXT, values_json TEXT)")
    con.execute("CREATE TABLE athlete_settings_history(id INTEGER PRIMARY KEY, setting_name TEXT, value_json TEXT,"
                " unit TEXT, effective_from TEXT, effective_to TEXT, source_system TEXT, source_record_id TEXT,"
                " UNIQUE(setting_name,effective_from,source_system))")
    con.execute("INSERT INTO athlete_settings_history(setting_name,value_json,effective_from,source_system)"
                " VALUES ('intervals_ftp_w','200','2025-01-01','intervals_icu')")
    start = datetime(2026, 1, 1, tzinfo=timezone.utc)
    times = json.dumps([(start + timedelta(seconds=s)).isoformat() for s in range(1300)])
    for n, (day, watts) in enumerate(watts_by_day.items(), 1):
        con.execute("INSERT INTO derived_session_features VALUES (?,?,'ride',1300,?,'f')", (n, day.isoformat(), n))
        con.execute("INSERT INTO activity_streams(activity_id,stream_name,time_basis,values_json)"
                    " VALUES (?,'timestamp','utc_timestamp',?)", (n, times))
        con.execute("INSERT INTO activity_streams(activity_id,stream_name,time_basis,values_json)"
                    " VALUES (?,'power','aligned_to_timestamp',?)", (n, json.dumps([watts] * 1300)))
    con.commit()
    return con


def test_bests_incremental_curve_and_year_compare():
    con = db({D - timedelta(days=30): 240, D - timedelta(days=400): 220})
    assert P.power_curve(con, D) is None
    assert P.build_power_bests(con) == {"computed": 2, "kept": 0, "removed": 0}
    assert P.build_power_bests(con) == {"computed": 0, "kept": 2, "removed": 0}
    got = P.power_curve(con, D, 90, "last_year")
    assert set(got["curve"]) == {"5", "60", "300", "480", "720", "1200"}     # no 60-min effort
    assert got["curve"]["1200"]["watts"] == 240 and got["compare"]["curve"]["1200"]["watts"] == 220
    assert got["eftp"]["watts"] == 228 and got["eftp"]["methods"] == ["20min_x_0.95"]      # flat power: no CP fit
    assert got["ftp"] == {"watts": 200, "source": "intervals_ftp_w"}


def test_cp_fit_and_single_source():
    best = {str(w): {"watts": 200 + 20000 / w, "activity_id": w, "date": "x"} for w in P.CP_WINDOWS}
    cp = P.critical_power(best)
    assert (cp["cp_w"], cp["w_prime_kj"], cp["efforts"]) == (200, 20.0, 4)
    got = P.eftp({"1200": best["1200"]})
    assert got["single_source"] and got["cp"] is None and got["methods"] == ["20min_x_0.95"]
    assert P.eftp({})["watts"] is None


@pytest.mark.parametrize("age,suggested", [(30, True), (5, False)])
def test_suggestion_needs_two_weeks(age, suggested):
    # an older modest ride gives the earlier days a value; the strong ride is `age` days old
    con = db({D - timedelta(days=60): 211, D - timedelta(days=age): 240})
    P.build_power_bests(con)
    assert (P.power_curve(con, D)["suggestion"] is not None) is suggested


def test_confirmation_is_the_only_write():
    con = db({D - timedelta(days=30): 240})
    P.build_power_bests(con)
    before = con.total_changes
    got = P.power_curve(con, D)
    assert got["suggestion"]["watts"] == 228 and con.total_changes == before and ftp_on(con, D.isoformat()) is None
    with pytest.raises(ValueError):
        P.confirm_ftp(con, 250, D)
    done = P.confirm_ftp(con, 228, D)
    assert ftp_on(con, D.isoformat()) == 228 and ftp_on(con, (D - timedelta(days=1)).isoformat()) is None
    assert done["zones"][3] == {"name": "Z4 阈值", "min_w": 207, "max_w": 239}
    assert P.power_curve(con, D)["suggestion"] is None


def test_routes():
    con = db({})
    app = FastAPI()
    register_power_routes(app, con, [])
    client = TestClient(app)
    assert client.get("/api/analytics/power-curve").status_code == 503
    P.build_power_bests(con)
    assert client.get("/api/analytics/power-curve?compare=last_year").status_code == 200
    assert client.post("/api/power/ftp-confirm", json={"watts": 228}).status_code == 409


def test_a_low_estimate_is_never_confirmable():
    con = db({D - timedelta(days=30): 150})
    P.build_power_bests(con)
    got = P.power_curve(con, D)
    assert got["suggestion"] is None and got["low_estimate"]["estimate_w"] == 142
    text = got["low_estimate"]["text"]
    assert "142 W" in text and "ramp" in text and "intervals" not in text
    con.execute("CREATE TABLE intervals_activity_reference(date_local TEXT, eftp REAL)")
    con.execute("INSERT INTO intervals_activity_reference VALUES (?,232)", (D.isoformat(),))
    assert "intervals.icu 估算 232 W" in P.power_curve(con, D)["low_estimate"]["text"]
    with pytest.raises(ValueError):
        P.confirm_ftp(con, 142, D)
    assert ftp_on(con, D.isoformat()) is None

"""Tests for personal heart zones and running threshold candidates."""
import json
from datetime import date, timedelta

import pytest
from fastapi import Depends, FastAPI, Header, HTTPException
from fastapi.testclient import TestClient

from app.db import Database
from app.hubanalytics.heart_zones import (
    confirm_zone_candidate,
    confirmed_zone_parameters,
    heart_zone_candidate,
    register_heart_zone_routes,
    running_threshold,
)

D = date(2025, 11, 25)


def _activity(con, aid, kind, day):
    con.execute("INSERT INTO activities(id,source_system,source_record_id,activity_type,start_time_utc,start_time_local,duration_s,distance_m) VALUES (?,?,?,?,?,?,?,?)",
                (aid, "test", str(aid), kind, f"{day}T10:00:00+00:00", f"{day} 10:00:00", 1900, 5700))


def _stream(con, aid, name, values, unit="bpm", basis="1s"):
    con.execute("INSERT INTO activity_streams(activity_id,stream_name,unit,time_basis,values_json) VALUES (?,?,?,?,?)",
                (aid, name, unit, basis, json.dumps(values)))


@pytest.fixture
def con(tmp_path):
    db = Database(tmp_path / "hub.sqlite3")
    db.initialize()
    yield db.connection
    db.close()


def test_candidate_separates_sport_uses_28_day_apple_median_and_rejects_spike(con):
    for i in range(28):
        con.execute("INSERT INTO wellness_daily(date_local,metric_name,value,unit,source_system) VALUES (?,?,?,?,?)",
                    ((D - timedelta(days=i)).isoformat(), "RestingHeartRate", 50 + (i % 3), "bpm", "healthkit_apple"))
    # 30-minute supported effort at 160, plus a one-second 220 spike.
    _activity(con, 1, "Ride", D - timedelta(days=2))
    _stream(con, 1, "heart_rate", [160] * 1800 + [220] + [160] * 99)
    # Running has different data and must not borrow cycling's max.
    _activity(con, 2, "Run", D - timedelta(days=1))
    _stream(con, 2, "heart_rate", [150] * 1900)
    out = heart_zone_candidate(con, D, "cycling")
    assert out["hr_max"] == 160
    assert out["lthr"] == 160 and out["lthr_method"] == "30min"
    assert out["hr_rest"] == 51 and out["resting_hr_samples"] == 28
    run = heart_zone_candidate(con, D, "running")
    assert run["hr_max"] == 150 and run["sport"] == "running"


def test_confirmation_is_explicit_atomic_and_readback_is_date_bounded(con):
    _activity(con, 1, "Ride", D)
    _stream(con, 1, "heart_rate", [160] * 1900)
    con.execute("INSERT INTO wellness_daily(date_local,metric_name,value,unit,source_system) VALUES (?,?,?,?,?)",
                (D.isoformat(), "RestingHeartRate", 50, "bpm", "healthkit_apple"))
    candidate = heart_zone_candidate(con, D, "cycling")
    assert con.execute("SELECT COUNT(*) FROM athlete_settings_history").fetchone()[0] == 0
    with pytest.raises(PermissionError):
        confirm_zone_candidate(con, candidate, candidate["candidate_token"])
    with pytest.raises(ValueError, match="stale_candidate_token"):
        confirm_zone_candidate(con, {**candidate, "hr_max": 220}, candidate["candidate_token"], authenticated=True)
    assert con.execute("SELECT COUNT(*) FROM athlete_settings_history").fetchone()[0] == 0
    saved = confirm_zone_candidate(con, candidate, candidate["candidate_token"], authenticated=True)
    assert saved["hr_max"] == 160
    assert confirm_zone_candidate(con, candidate, candidate["candidate_token"], authenticated=True) == saved
    assert con.execute("SELECT COUNT(*) FROM athlete_settings_history").fetchone()[0] == 1
    assert confirmed_zone_parameters(con, D, "cycling") == {"hr_max": 160, "hr_rest": 50, "lthr": 160}
    assert confirmed_zone_parameters(con, D - timedelta(days=1), "cycling") == {"hr_max": None, "hr_rest": None, "lthr": None}
    with pytest.raises(ValueError, match="stale_candidate_token"):
        confirm_zone_candidate(con, candidate, "bad", authenticated=True)
    con.execute("UPDATE wellness_daily SET value=52")
    with pytest.raises(ValueError, match="stale_candidate_token"):
        confirm_zone_candidate(con, candidate, candidate["candidate_token"], authenticated=True)


def test_running_threshold_returns_pace_zones_from_sustained_speed(con):
    _activity(con, 3, "Run", D)
    _stream(con, 3, "speed", [3.0] * 1800, unit="m/s")
    out = running_threshold(con, D)
    assert out["threshold_pace_s_per_km"] == pytest.approx(333.3, abs=.1)
    assert set(out["pace_zones"]) == {"z1", "z2", "z3", "z4", "z5"}
    assert out["evidence_level"] == "custom_unvalidated"


def test_aligned_provider_clock_and_missing_slots_do_not_stitch_efforts(con):
    _activity(con, 1, "Ride", D)
    _stream(con, 1, "time", list(range(900)) + list(range(3600, 4500)), unit="s", basis="provider_time_stream")
    _stream(con, 1, "heartrate", [170]*1800, basis="provider_time_stream")
    _activity(con, 2, "Run", D)
    _stream(con, 2, "speed", [4.0]*900 + [None] + [4.0]*900, unit="m/s")
    zone = heart_zone_candidate(con, D, "cycling")
    assert zone["hr_max"] == 170 and zone["lthr"] is None
    assert running_threshold(con, D)["threshold_pace_s_per_km"] is None


def test_running_uses_cumulative_distance_deltas_and_declared_units(con):
    _activity(con, 1, "Run", D)
    _stream(con, 1, "distance", [i * .003 for i in range(1801)], unit="km")
    assert running_threshold(con, D)["threshold_pace_s_per_km"] == pytest.approx(333.3, abs=.1)
    _stream(con, 1, "speed", [14.4]*1800, unit="km/h")
    assert running_threshold(con, D)["threshold_pace_s_per_km"] == 250.0


def test_resting_hr_only_counts_current_apple_days_and_not_garmin_or_deleted(con):
    from app.healthkit.raw import MIGRATION

    con.executescript(MIGRATION)
    typ = "HKQuantityTypeIdentifierRestingHeartRate"
    for uid, snapshot, value, source, expected in (("a", "old", 99, "com.apple.health.watch", 1),
                                                   ("a", "new", 54, "com.apple.health.watch", 1),
                                                   ("a", "partial", 90, "com.apple.health.watch", 2),
                                                   ("g", "garmin", 98, "com.garmin.connect.mobile", 1),
                                                   ("d", "deleted", 31, "com.apple.health.watch", 1)):
        body = dict(start=1764001800, timezone="Asia/Hong_Kong", value=value, unit="count/min", source={"bundle": source})
        con.execute("INSERT INTO healthkit_raw_samples(type,uuid,part,hash,snapshot,expected,body_json) VALUES (?,?,0,?,?,?,?)",
                    (typ, uid, snapshot, snapshot, expected, json.dumps(body)))
    con.execute("INSERT INTO healthkit_raw_tombstones(type,uuid) VALUES (?, 'd')", (typ,))
    result = heart_zone_candidate(con, D, "cycling")
    assert result["hr_rest"] == 54 and result["resting_hr_samples"] == 1


def test_standalone_routes_require_auth_and_reject_invalid_inputs(con):
    app = FastAPI()

    def require(authorization: str = Header("")):
        if authorization != "test-only":
            raise HTTPException(401)

    with pytest.raises(ValueError, match="authentication_required"):
        register_heart_zone_routes(FastAPI(), con, [], write_auth=[Depends(require)])
    register_heart_zone_routes(app, con, [Depends(require)], write_auth=[Depends(require)])
    client = TestClient(app)
    url = "/api/analytics/heart-zones"
    assert client.post(url + "/confirm", json={}).status_code == 401
    headers = {"Authorization": "test-only"}
    assert client.get(url + "/candidate?sport=swimming", headers=headers).status_code == 422
    assert client.post(url + "/confirm", headers=headers, json={"candidate": []}).status_code == 422

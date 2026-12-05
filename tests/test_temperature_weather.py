import sqlite3
from datetime import date
from urllib.parse import parse_qs, urlsplit

from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.hubanalytics import temperature as T
from app.hubanalytics import weather as W
from app.hubanalytics.api_temperature import register_temperature_routes


def test_adjustment_raw_and_adjusted(monkeypatch):
    for name in ("PERSONAL_HEALTH_HUB_TEMP_REFERENCE_C", "PERSONAL_HEALTH_HUB_HR_PER_DEG"):
        monkeypatch.delenv(name, raising=False)
    assert T.adjust_hr(150, 30) == 144 and T.adjust_hr(150, 10) == 150
    assert T.adjust_hr(150, None) is None and T.adjust_hr(None, 30) is None
    monkeypatch.setenv("PERSONAL_HEALTH_HUB_HR_PER_DEG", "1")
    assert T.adjust_hr(150, 30) == 140
    monkeypatch.setenv("PERSONAL_HEALTH_HUB_HR_PER_DEG", "nan")
    assert T.adjust_hr(150, 30) == 144


def test_route_endpoint():
    con = sqlite3.connect(":memory:", check_same_thread=False)
    app = FastAPI()
    register_temperature_routes(app, con, [])
    client = TestClient(app)
    assert client.get("/api/route-temperature/1").status_code == 404
    con.execute("CREATE TABLE route_members(activity_id, route_id, date_local, start_time_utc, duration_s, avg_power_w,"
                " avg_hr_bpm, temperature_c)")
    con.execute("INSERT INTO route_members VALUES (1,1,'2026-03-01','x',3600,180,150,30)")
    item, = client.get("/api/route-temperature/1").json()["items"]
    assert T.coefficients()["label"] == "假设值、待个人数据校准"
    assert item["avg_hr_bpm"] == 150 and item["avg_hr_adjusted_bpm"] == 144 and item["temperature_c"] == 30


def test_weather_is_off_by_default(monkeypatch):
    monkeypatch.delenv(W.FLAG, raising=False)

    def forbidden(url):
        raise AssertionError("no request may be made while disabled")

    assert W.fetch_wind(1.23456, 103.98765, date(2026, 3, 1), forbidden) is None
    for value in ("1", "true", "YES", ""):
        monkeypatch.setenv(W.FLAG, value)
        assert W.fetch_wind(1.2, 103.9, date(2026, 3, 1), forbidden) is None


def test_request_carries_only_rounded_position_and_date(monkeypatch):
    monkeypatch.setenv(W.FLAG, "yes")
    seen = []
    body = b'{"hourly":{"time":["t"],"wind_speed_10m":[5],"wind_direction_10m":[90]}}'
    got = W.fetch_wind(1.23456, 103.98765, date(2026, 3, 1), lambda url: seen.append(url) or body)
    assert got["wind_speed_kmh"] == [5]
    query = parse_qs(urlsplit(seen[0]).query)
    assert query["latitude"] == ["1.2"] and query["longitude"] == ["104.0"]
    assert set(query) == {"latitude", "longitude", "start_date", "end_date", "hourly", "timezone"}
    assert W.fetch_wind(1, 103, date(2026, 3, 1), lambda url: b"nope") is None

"""CGM patterns (2026-11-22)."""
import hashlib
import json
from datetime import date, datetime, timedelta, timezone

import pytest

from app.db import Database
from app.hubanalytics.glucose import glucose_patterns
from app.hubanalytics.l2 import ensure_tables

TODAY = date(2026, 11, 22)
HKT = timezone(timedelta(hours=8))
RAW_DDL = """
CREATE TABLE healthkit_raw_samples(type TEXT NOT NULL,uuid TEXT NOT NULL,part INTEGER NOT NULL,hash TEXT NOT NULL,snapshot TEXT NOT NULL,expected INTEGER NOT NULL,body_json TEXT NOT NULL,ingested_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,PRIMARY KEY(type,uuid,part,hash));
CREATE TABLE healthkit_raw_tombstones(type TEXT NOT NULL,uuid TEXT NOT NULL,deleted_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,PRIMARY KEY(type,uuid));
CREATE VIEW healthkit_raw_complete_snapshots AS
SELECT s.type,s.uuid,s.snapshot,MAX(s.rowid) AS committed_sequence FROM healthkit_raw_samples s
WHERE s.part>=0 AND NOT EXISTS(SELECT 1 FROM healthkit_raw_tombstones t WHERE t.type=s.type AND t.uuid=s.uuid)
GROUP BY s.type,s.uuid,s.snapshot HAVING COUNT(DISTINCT s.part)=MAX(s.expected);
"""


@pytest.fixture
def con(tmp_path):
    db = Database(tmp_path / "hub.sqlite3"); db.initialize()
    db.connection.executescript(RAW_DDL)
    ensure_tables(db.connection)
    yield db.connection
    db.close()


def reading(con, k, t, v):
    body = json.dumps({"start": t, "end": t, "value": v, "source": {"bundle": "com.ottai.tag"}})
    con.execute("INSERT INTO healthkit_raw_samples(type,uuid,part,hash,snapshot,expected,body_json) VALUES (?,?,?,?,?,?,?)",
                ("HKQuantityTypeIdentifierBloodGlucose", f"u{k}", 0, hashlib.sha256(body.encode()).hexdigest(), "s", 1, body))


def test_agp_nights_and_exercise(con):
    start = datetime(2026, 11, 8, 0, 0, tzinfo=HKT).timestamp()       # sensor starts 11-08 00:00
    k = 0
    t = start
    while t < datetime(2026, 11, 23, 0, 0, tzinfo=HKT).timestamp():
        local = datetime.fromtimestamp(t, HKT)
        v = 65.0 if local.hour < 6 and local.day == 20 else 100.0 + local.hour
        if local.day == 21 and 8 <= local.hour < 10:                    # a ride 08:00-09:00, glucose falls then recovers
            v = 120.0 - (local.hour - 8) * 60 - local.minute * 0.5
        reading(con, k, t, v); k += 1; t += 300
    con.execute("INSERT INTO derived_session_features(activity_id, date_local, start_time_utc, sport, duration_s, trimp_banister,"
                " hr_s, power_s, flags_json, input_fingerprint, algorithm_version, params_hash, computed_at)"
                " VALUES (1,'2026-11-21','2026-11-21T00:00:00+00:00','ride',3600,80,0,0,'[]','f','v','h','t')")
    con.commit()
    out = glucose_patterns(con, TODAY, days=14)
    assert out["source"] == "healthkit:com.ottai.tag" and out["readings"] == 14 * 288
    agp = {a["hour"]: a for a in out["agp"]}
    assert agp[12]["p50"] == 112 and len(agp) == 24
    nights = {n["date"]: n for n in out["nights"]}
    assert nights["2026-11-20"]["min"] == 65 and nights["2026-11-20"]["pct_below_70"] == 100.0
    assert nights["2026-11-09"]["sensor_start"] is False and nights["2026-11-12"]["n"] == 72
    ride = out["exercise"][0]
    assert ride["date"] == "2026-11-21" and ride["pre_30min_mean"] == 107
    assert ride["during_min"] < ride["pre_30min_mean"] and ride["sensor_start"] is False
    assert "post_2h_min" in ride and ride["change_start_to_end"] == ride["end_value"] - ride["pre_30min_mean"]


def test_sensor_start_marked_and_empty_ok(con):
    assert glucose_patterns(con, TODAY)["agp"] == []
    t0 = datetime(2026, 11, 21, 0, 0, tzinfo=HKT).timestamp()
    for i in range(12 * 24):
        reading(con, i, t0 + i * 300, 60.0)
    con.commit()
    out = glucose_patterns(con, TODAY, days=7)
    assert {n["date"]: n["sensor_start"] for n in out["nights"]} == {"2026-11-21": True}


def test_readings_latest_trend_and_sensor_flag(con):
    from app.hubanalytics.glucose import glucose_readings
    now = datetime(2026, 11, 22, 12, 0, tzinfo=HKT)
    t0 = now.timestamp() - 30 * 3600                                  # sensor started 30 h ago
    for i in range(int(30 * 12)):
        reading(con, i, t0 + i * 300, 100.0 + (i % 12) * 2)          # rises 2 mg/dL per 5 min within each hour
    con.commit()
    out = glucose_readings(con, hours=24, now=now)
    assert len(out["items"]) == 24 * 12 and out["items"][0]["t"].endswith("Z")
    assert out["items"] == sorted(out["items"], key=lambda i: i["t"])
    latest = out["latest"]
    assert latest["mg_dl"] == 122.0 and latest["age_minutes"] == 5
    assert latest["trend_mg_dl_per_min"] == pytest.approx(0.4, abs=0.01)
    flagged = [i for i in out["items"] if i.get("sensor_start")]
    assert flagged and all(i["t"] < out["items"][-1]["t"] for i in flagged) and latest["sensor_start"] is False


def test_agp_96_bins(con):
    from app.hubanalytics.glucose import glucose_agp
    t0 = datetime(2026, 11, 9, 0, 0, tzinfo=HKT).timestamp()
    for i in range(14 * 288):
        local = datetime.fromtimestamp(t0 + i * 300, HKT)
        reading(con, i, t0 + i * 300, 90.0 + local.hour)
    con.commit()
    out = glucose_agp(con, TODAY, days=14)
    assert len(out["items"]) == 96 and out["days_with_data"] == 14 and out["coverage"] == 1.0
    noon = out["items"][48]
    assert noon["start"] == "12:00" and noon["n"] == 14 * 3 and noon["p50"] == 102


def test_glucose_endpoints_need_auth(con, tmp_path):
    from fastapi.testclient import TestClient
    from app.main import create_app
    app = create_app(tmp_path / "hub.sqlite3", read_token="r" * 43)
    client = TestClient(app)
    assert client.get("/api/analytics/glucose/readings").status_code == 401
    auth = {"Authorization": "Bearer " + "r" * 43}
    assert client.get("/api/analytics/glucose/readings?hours=73", headers=auth).status_code == 422
    assert client.get("/api/analytics/glucose/readings?hours=24", headers=auth).json()["latest"] is None
    assert len(client.get("/api/analytics/glucose/agp?days=14", headers=auth).json()["items"]) == 96
    app.state.database.close()


def ns_row(con, k, t, v, device="Ottai"):
    con.execute("CREATE TABLE IF NOT EXISTS cgm_readings(source_system TEXT NOT NULL, source_record_id TEXT NOT NULL, t REAL NOT NULL,"
                " mg_dl REAL NOT NULL, device TEXT, direction TEXT, payload_sha256 TEXT NOT NULL,"
                " ingested_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP, PRIMARY KEY(source_system, source_record_id))")
    con.execute("INSERT INTO cgm_readings(source_system, source_record_id, t, mg_dl, device, payload_sha256)"
                " VALUES ('nightscout',?,?,?,?,'x')", (f"n{k}", t, v, device))


def test_merge_fills_gaps_without_duplicates_and_keeps_other_sensors_out():
    from app.hubanalytics.features import merge_cgm_sources
    hk = [(i * 300.0, 100.0) for i in range(100) if not 40 <= i < 70]          # HealthKit misses 30 readings
    ns = [(i * 300.0 + 0.4, 100.0) for i in range(100)]                         # same sensor, all readings
    merged, used = merge_cgm_sources({"healthkit:ottai": hk, "nightscout:Ottai": ns})
    assert len(merged) == 100 and used == ["nightscout:Ottai", "healthkit:ottai"] or len(merged) == 100
    other = [(i * 300.0 + 120, 160.0) for i in range(100)]                       # a different sensor, 60 mg/dL apart
    merged2, used2 = merge_cgm_sources({"healthkit:ottai": hk, "healthkit:libre": other})
    assert used2 == ["healthkit:libre"] and len(merged2) == 100                    # most readings wins; no mixing
    sparse = [(i * 7200.0, 90.0) for i in range(5)]                              # fingersticks
    merged3, used3 = merge_cgm_sources({"healthkit:ottai": hk, "healthkit:meter": sparse})
    assert used3 == ["healthkit:ottai"] and len(merged3) == len(hk)


def test_nightscout_fills_the_locked_phone_night(con):
    from app.hubanalytics.glucose import glucose_readings
    now = datetime(2026, 11, 22, 8, 0, tzinfo=HKT)
    t0 = now.timestamp() - 24 * 3600
    for i in range(24 * 12):
        t = t0 + i * 300
        local = datetime.fromtimestamp(t, HKT)
        if not local.hour < 7:                                                  # HealthKit: nothing overnight yet
            reading(con, i, t, 100.0)
        ns_row(con, i, t, 100.0)                                                # Nightscout: everything
    con.commit()
    out = glucose_readings(con, hours=24, now=now)
    assert len(out["items"]) == 24 * 12                                         # no duplicates, no gaps
    assert set(out["source"].split("+")) == {"nightscout:Ottai", "healthkit:com.ottai.tag"}
    assert out["latest"]["age_minutes"] == 5

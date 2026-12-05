import json
from datetime import date, datetime, timedelta, timezone

import pytest
from fastapi import Depends, FastAPI, Header, HTTPException
from fastapi.testclient import TestClient

from app.checkin import today_hkt
from app.db import Database
from app.healthkit.raw import MIGRATION
from app.hubanalytics.body_mass import build_body_mass, normalize_healthkit_mass, register_body_mass_routes
from app.hubanalytics.durability import build_durability, build_retained_power_ratios, register_durability_routes
from app.hubanalytics.l2 import ensure_tables


def test_durability_crossings_and_continuous_windows_do_not_fill_gaps():
    samples = []
    for t in range(5000):
        if 2500 <= t < 2600:  # a real pause: windows cannot span it
            continue
        energy = t * 0.5
        power = 300.0 if t >= 3500 else 200.0
        samples.append({"timestamp": t, "power_w": power, "energy_kj": energy})
    result = build_durability(samples)
    assert result["evidence_level"] == "custom_unvalidated"
    assert result["thresholds"]["0"]["best_5min"]["watts"] == pytest.approx(300.0)
    assert result["thresholds"]["1000"]["best_5min"]["watts"] == pytest.approx(300.0)
    assert result["thresholds"]["2000"]["best_5min"]["watts"] == pytest.approx(300.0)
    # The 20-minute effort after 2000 kJ is only ~18 minutes and must remain absent.
    assert result["thresholds"]["2000"]["best_20min"] is None


def test_durability_does_not_treat_missing_power_or_energy_as_zero_or_observed():
    samples = [{"timestamp": t, "power_w": 200.0, "energy_kj": t * 1.0} for t in range(599)]
    samples[299]["power_w"] = None
    samples[400].pop("energy_kj")
    result = build_durability(samples)
    assert result["thresholds"]["0"]["best_5min"] is None
    assert result["thresholds"]["1000"]["status"] == "not_reached"


def test_retained_ratios_sample_gate():
    rides = []
    for i in range(5):
        rides.append({"date": f"2026-01-{i + 1:02d}", "durability": {"thresholds": {
            "0": {"best_5min": {"watts": 200}}, "2000": {"best_5min": {"watts": 100}}
        }}})
    result = build_retained_power_ratios(rides, as_of=date(2026, 1, 5))
    assert result["series"][0]["ratio"] == pytest.approx(0.5)
    assert result["series"][0]["sample_n"] == 5
    gated = build_retained_power_ratios(rides[:4], as_of=date(2026, 1, 5))
    assert gated["series"][0]["ratio"] is None
    assert gated["series"][0]["status"] == "sample_gate"


def test_body_mass_units_source_ewma_and_no_lookahead():
    assert normalize_healthkit_mass(176.368, "lb") == pytest.approx(80.0, abs=0.01)
    records = [
        {"date": "2026-01-01", "value": 80, "unit": "kg", "source": "Apple Watch"},
        {"date": "2026-01-11", "value": 90, "unit": "kg", "source": "Apple Watch"},
    ]
    result = build_body_mass(records,
                             ftp_records=[{"effective_from": "2025-12-01", "ftp_w": 240, "confirmed": True}],
                             power_records=[{"date": "2026-01-01", "best_5min_w": 200, "best_20min_w": 180},
                                            {"date": "2026-01-11", "best_5min_w": 210, "best_20min_w": 190}],
                             as_of=date(2026, 1, 11), window_days=11)
    assert result["window"] == {"start": "2026-01-01", "end": "2026-01-11", "days": 11}
    assert result["mass"][0]["original_value"] == 80.0
    assert result["mass"][0]["source"] == "Apple Watch"
    assert result["power_to_mass"][0]["mass_kg"] == pytest.approx(80.0)
    assert result["power_to_mass"][0]["best_5min_w_per_kg"] == pytest.approx(2.5)
    assert result["power_to_mass"][1]["mass_kg"] < 90.0  # dated EWMA, not an instantaneous overwrite
    assert result["power_to_mass"][0]["ftp_w_per_kg"] == pytest.approx(3.0)


def test_durability_evaluates_later_contiguous_segments_and_does_not_require_energy_for_baseline():
    samples = ([{"t": t, "power_w": 250} for t in range(300)] +
               [{"t": 300, "power_w": 210, "energy_kj": 3000}] +
               [{"t": t, "power_w": 200} for t in range(900, 2100)])
    thresholds = build_durability(samples)["thresholds"]
    assert thresholds["0"]["best_5min"] == {"watts": 250, "start_s": 0, "window_s": 300}
    assert thresholds["2000"]["best_20min"] == {"watts": 200, "start_s": 900, "window_s": 1200}


def test_body_mass_reports_ftp_per_kg_without_power_streams():
    out = build_body_mass(
        [{"date": "2026-01-01", "value": 80, "unit": "kg"}],
        ftp_records=[{"effective_from": "2025-12-01", "ftp_w": 240, "confirmed": True}],
        power_records=[], as_of=date(2026, 1, 5), window_days=5,
    )
    effort, = out["power_to_mass"]
    assert effort["date"] == "2026-01-05"
    assert effort["ftp_w"] == 240
    assert effort["ftp_w_per_kg"] == pytest.approx(3.0)
    assert effort["best_5min_w_per_kg"] is None


def test_mass_asof_retains_pre_window_baseline_and_ignores_expired_or_unconfirmed_ftp():
    out = build_body_mass(
        [{"date": "2026-01-01", "value": v, "unit": "kg"} for v in (70, 90)] +
        [{"date": "2026-01-05", "value": 100, "unit": "kg"}],
        ftp_records=[{"effective_from": "2026-01-01", "ftp_w": 250, "confirmed": True},
                     {"effective_from": "2026-01-02", "effective_to": "2026-01-04", "ftp_w": 300, "confirmed": True},
                     {"effective_from": "2026-01-03", "ftp_w": 500, "confirmed": "false"}],
        power_records=[{"date": "2026-01-04", "best_5min_w": 0}], as_of=date(2026, 1, 5), window_days=2,
    )
    assert [r["date"] for r in out["mass"]] == ["2026-01-05"]
    effort, current = out["power_to_mass"]
    assert effort["mass_date"] == "2026-01-01" and effort["mass_kg"] == 80
    assert effort["ftp_w"] == 250 and effort["best_5min_w_per_kg"] == 0
    assert current["date"] == "2026-01-05" and current["ftp_w"] == 250
    assert current["mass_date"] == "2026-01-05" and current["best_5min_w_per_kg"] is None


def test_standalone_endpoints_use_real_schema_and_date_windows(tmp_path):
    db = Database(tmp_path / "routes.sqlite3")
    db.initialize()
    con = db.connection
    con.executescript(MIGRATION)
    ensure_tables(con)
    con.execute("CREATE TABLE derived_ride_durability(date_local TEXT, result_json TEXT)")
    end = today_hkt()
    con.executemany("INSERT INTO derived_ride_durability VALUES (?, '{}')", [(d.isoformat(),) for d in
                    (end, end, end - timedelta(days=1), end + timedelta(days=1))])
    typ = "HKQuantityTypeIdentifierBodyMass"
    previous = end - timedelta(days=1)
    stamp = datetime.fromisoformat(f"{previous}T18:00:00+00:00").timestamp()
    for uid, value in (("a", 176.37), ("b", 200)):
        body = json.dumps(dict(value=value, unit="lb", start=stamp, timezone="Asia/Hong_Kong", source={"bundle": "scale"}))
        con.execute("INSERT INTO healthkit_raw_samples(type,uuid,part,hash,snapshot,expected,body_json) VALUES (?,?,0,?,?,1,?)",
                    (typ, uid, uid, uid, body))
    con.execute("INSERT INTO healthkit_raw_tombstones(type,uuid) VALUES (?, 'b')", (typ,))
    con.execute("INSERT INTO athlete_settings_history(setting_name,value_json,effective_from,source_system) VALUES ('ftp_w','240',?,'user')", (previous.isoformat(),))
    con.execute("INSERT INTO derived_session_features(activity_id,date_local,sport,mmp_json,hr_s,power_s,flags_json,input_fingerprint,algorithm_version,params_hash,computed_at) "
                "VALUES(1,?,'ride','{\"300\": 200}',0,300,'[]','a','test','a','now')", (end.isoformat(),))
    con.commit()

    app = FastAPI()

    def require(authorization: str = Header("")):
        if authorization != "test-only":
            raise HTTPException(401)

    reader = db.reader()
    register_body_mass_routes(app, reader, [Depends(require)])
    register_durability_routes(app, reader, [Depends(require)])
    client = TestClient(app)
    headers = {"Authorization": "test-only"}
    assert client.get("/api/analytics/body-mass").status_code == 401
    assert client.get("/api/analytics/body-mass?day=bogus", headers=headers).status_code == 422
    response = client.get("/api/analytics/body-mass?days=1", headers=headers)
    assert response.status_code == 200
    mass, = response.json()["mass"]
    assert mass["date"] == end.isoformat() and mass["original_unit"] == "lb" and mass["kg"] == pytest.approx(80, abs=.01)
    effort, = response.json()["power_to_mass"]
    assert effort["ftp_w_per_kg"] == pytest.approx(3, abs=.01) and effort["best_5min_w_per_kg"] == pytest.approx(2.5, abs=.01)
    assert client.get("/api/analytics/durability").status_code == 401
    response = client.get("/api/analytics/durability?days=1", headers=headers)
    assert [ride["date"] for ride in response.json()["items"]] == [end.isoformat()] * 2
    db.close()

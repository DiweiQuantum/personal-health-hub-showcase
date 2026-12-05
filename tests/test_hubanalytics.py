"""Hub analytics v1 (2026-11-22): formulas, batch job, read API."""
import math
from datetime import date, timedelta
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app.db import Database
from app.hubanalytics.core import banister_trimp, ewma_load, pearson, percentile, robust_baseline
from app.hubanalytics.jobs import compute
from app.main import create_app
from app.reconcile import reconcile_new

READ = "r" * 43


# --- formulas (hand-derived reference values) -------------------------------------------

def test_banister_trimp_reference_value():
    # HRr = (150-50)/(190-50) = 0.714286; 60 * 0.714286 * 0.64 * e^(1.92*0.714286) = 108.09
    assert banister_trimp(3600, 150, 50, 190) == pytest.approx(108.09, abs=0.05)
    # women's coefficient
    assert banister_trimp(3600, 150, 50, 190, k=1.67) == pytest.approx(60 * 0.7142857 * 0.64 * math.exp(1.67 * 0.7142857), rel=1e-6)


def test_banister_trimp_guards():
    assert banister_trimp(None, 150, 50, 190) is None
    assert banister_trimp(3600, None, 50, 190) is None
    assert banister_trimp(3600, 150, 190, 190) is None           # HRmax <= HRrest
    assert banister_trimp(3600, 40, 50, 190) == 0.0               # HRr clamped at 0
    assert banister_trimp(3600, 250, 50, 190) == pytest.approx(60 * 0.64 * math.exp(1.92))  # clamped at 1


def test_ewma_reaches_one_minus_inverse_e_after_one_time_constant():
    start = date(2026, 1, 1)
    loads = {start + timedelta(days=i): 100.0 for i in range(42)}
    rows = ewma_load(loads, start, start + timedelta(days=41))
    assert rows[-1]["ctl"] == pytest.approx(100 * (1 - math.exp(-1)), abs=1e-9)
    assert rows[6]["atl"] == pytest.approx(100 * (1 - math.exp(-1)), abs=1e-9)
    assert rows[0]["tsb"] == 0.0
    assert rows[1]["tsb"] == pytest.approx(rows[0]["ctl"] - rows[0]["atl"])


def test_ewma_decays_on_rest_days():
    start = date(2026, 1, 1)
    rows = ewma_load({start: 100.0}, start, start + timedelta(days=7))
    assert rows[7]["atl"] == pytest.approx(rows[0]["atl"] * math.exp(-7 / 7))


def test_robust_baseline_positions():
    start = date(2026, 1, 1)
    series = {start + timedelta(days=i): 60.0 + (i % 3 - 1) for i in range(35)}   # 59/60/61 baseline
    for i in range(35, 42):
        series[start + timedelta(days=i)] = 70.0                                   # clear rise
    rows = {r["date"]: r for r in robust_baseline(series)}
    assert rows[start]["state"] == "insufficient_data"
    assert rows[start + timedelta(days=34)]["state"] == "within"
    last = rows[start + timedelta(days=41)]
    assert last["state"] == "above" and last["z7"] > 3 and last["baseline_n"] == 28


def test_robust_baseline_needs_enough_data_and_ignores_nonpositive():
    start = date(2026, 1, 1)
    series = {start + timedelta(days=i): 50.0 for i in range(10)}
    series[start + timedelta(days=10)] = 0.0
    rows = robust_baseline(series)
    assert all(r["state"] == "insufficient_data" for r in rows)
    assert len(rows) == 10


def test_percentile_and_pearson():
    assert percentile([1, 2, 3, 4], 0.5) == 2.5
    assert pearson([1, 2, 3], [2, 4, 6]) == pytest.approx(1.0)
    assert pearson([1, 1, 1], [1, 2, 3]) is None


# --- batch job and API on a synthetic hub ----------------------------------------------

@pytest.fixture
def hub(tmp_path: Path):
    db = Database(tmp_path / "hub.sqlite3"); db.initialize()
    con = db.connection
    start = date(2026, 9, 1)
    for i in range(60):
        day = start + timedelta(days=i)
        con.execute("INSERT INTO wellness_daily(date_local, metric_name, value, unit, source_system) VALUES (?,?,?,?,?)",
                    (day.isoformat(), "restingHR", 50.0 + (i % 3), "bpm", "intervals_icu"))
        if i % 2 == 0:
            con.execute(
                "INSERT INTO activities(source_system, source_record_id, activity_type, start_time_utc, start_time_local,"
                " duration_s, distance_m, average_hr_bpm, max_hr_bpm) VALUES (?,?,?,?,?,?,?,?,?)",
                ("garmin_fit", f"g{i}", "road_biking", f"{day.isoformat()}T00:00:00+00:00", f"{day.isoformat()} 08:00:00",
                 3600.0, 30000.0, 140.0, 185.0 + (i % 5)))
    # a session without heart rate and a duplicate from another source
    con.execute("INSERT INTO activities(source_system, source_record_id, activity_type, start_time_utc, start_time_local,"
                " duration_s, distance_m) VALUES ('strava_export','s1','Ride','2026-09-01T00:00:05+00:00','2026-09-01T08:00:05',3600,30000)")
    con.commit()
    reconcile_new(con)
    yield db, tmp_path
    db.close()


def test_compute_writes_derived_tables_and_counts_duplicates_once(hub):
    db, _ = hub
    result = compute(db.connection, today=date(2026, 10, 31))
    params, summary = result["params"], result["summary"]
    assert params["hr_rest"] == 51.0 and params["hr_max"] >= 185
    assert summary["sessions"] == 30            # strava duplicate merged into the 2026-09-01 garmin session
    assert summary["sessions_with_load"] == 30
    con = db.connection
    first = con.execute("SELECT sessions, sessions_with_load FROM derived_daily_load WHERE date_local='2026-09-01'").fetchone()
    assert tuple(first) == (1, 1)
    assert con.execute("SELECT COUNT(*) FROM derived_daily_load").fetchone()[0] == 61   # 09-01 .. 10-31
    assert con.execute("SELECT COUNT(*) FROM derived_daily_baseline WHERE metric='restingHR' AND state!='insufficient_data'").fetchone()[0] > 0
    again = compute(con, today=date(2026, 10, 31))     # idempotent replace
    assert con.execute("SELECT COUNT(*) FROM derived_daily_load").fetchone()[0] == 61
    assert again["summary"]["sessions"] == 30


def test_api_requires_token_reports_503_before_compute_and_metadata_after(hub):
    db, tmp_path = hub
    app = create_app(tmp_path / "hub.sqlite3", read_token=READ)
    client = TestClient(app)
    auth = {"Authorization": f"Bearer {READ}"}
    assert client.get("/api/analytics/training-load").status_code == 401
    assert client.get("/api/analytics/training-load", headers=auth).status_code == 503
    compute(db.connection, today=date(2026, 10, 31))
    body = client.get("/api/analytics/training-load?days=30", headers=auth).json()
    assert body["algorithm"] == "banister-trimp-ewma-v1" and body["evidence_level"] == "peer_reviewed_method"
    assert len(body["items"]) == 30 and body["items"][-1]["date"] == "2026-10-31"
    assert body["params"]["k"] == 1.92 and body["caveats"]
    base = client.get("/api/analytics/baselines?metric=restingHR", headers=auth).json()
    assert base["latest"]["state"] in {"above", "within", "below"}
    assert client.get("/api/analytics/baselines?metric=nope", headers=auth).status_code == 422
    app.state.database.close()

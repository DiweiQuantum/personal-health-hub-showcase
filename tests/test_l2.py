"""L2 derived layer (2026-11-22): feature formulas, incremental job, HealthKit daily, periods, API, export."""
import hashlib
import json
import math
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app.archive_job import normalized_exports
from app.db import Database
from app.hubanalytics import features as f
from app.hubanalytics.jobs import compute
from app.hubanalytics.l2 import compute_l2, sport_of
from app.main import create_app
from app.reconcile import reconcile_new

READ = "r" * 43
TODAY = date(2026, 11, 22)


# --- formulas ---------------------------------------------------------------------------

def test_to_grid_fills_short_gaps_and_breaks_long_ones():
    grid = f.to_grid([0, 1, 4, 30, 31], [100, 110, 120, 130, 140])
    assert [grid[s] for s in range(0, 5)] == [100, 110, 110, 110, 120]
    assert 5 not in grid and 29 not in grid          # 26-s gap is a pause
    assert f.segments(grid) == [[100, 110, 110, 110, 120], [130, 140]]


def test_normalized_power_constant_and_variable():
    steady = {s: 200.0 for s in range(1800)}
    assert f.normalized_power(steady) == pytest.approx(200.0)
    assert f.normalized_power({s: 200.0 for s in range(600)}) is None          # < 20 min
    # 60-s blocks alternating 300 W / 100 W: NP is above the 200 W mean
    blocks = {s: (300.0 if (s // 60) % 2 == 0 else 100.0) for s in range(3600)}
    np_w = f.normalized_power(blocks)
    assert 200 < np_w < 300
    rolled = [m ** 4 for m in f.rolling_means([blocks[s] for s in range(3600)], 30)]
    assert np_w == pytest.approx((sum(rolled) / len(rolled)) ** 0.25)


def test_mean_max_respects_segments():
    power = {s: 100.0 for s in range(400)}
    power.update({s: 400.0 for s in range(1000, 1010)})                         # separate 10-s sprint
    mmp = f.mean_max(power)
    assert mmp["5"] == 400.0 and mmp["60"] == 100.0 and mmp["300"] == 100.0 and mmp["1200"] is None


def test_edwards_zones():
    hr = {s: 0.95 * 200 for s in range(600)}                                    # 10 min in z5
    hr.update({s: 0.65 * 200 for s in range(600, 1200)})                        # 10 min in z2
    hr.update({s: 0.40 * 200 for s in range(1200, 1260)})                       # 1 min below z1
    z = f.hr_zones(hr, 200)
    assert z["zone_s"] == [60, 0, 600, 0, 0, 600]
    assert z["edwards_trimp"] == pytest.approx(10 * 5 + 10 * 2)
    assert f.hr_zones(hr, None) is None


def test_decoupling():
    hr = {s: 140.0 for s in range(5000)}
    flat = {s: 200.0 for s in range(5000)}
    assert f.decoupling(flat, hr) == pytest.approx(0.0)
    fading = {s: (200.0 if s < 600 + 2200 else 180.0) for s in range(5000)}    # second half 10 % lower
    assert f.decoupling(fading, hr) == pytest.approx(10.0, abs=0.01)
    assert f.decoupling({s: 200.0 for s in range(3000)}, hr) is None            # < 60 min after warm-up


def test_tss_and_if():
    intensity, stress = f.tss(3600, 250, 250)
    assert intensity == 1.0 and stress == pytest.approx(100.0)
    assert f.tss(3600, 250, None) == (None, None)


def test_glucose_summary_and_gmi():
    readings = [60] * 10 + [100] * 70 + [150] * 10 + [200] * 8 + [260] * 2
    g = f.glucose_summary(readings, expected=100)
    assert g["n"] == 100 and g["coverage"] == 1.0
    assert g["tbr_70"] == 10 and g["tbr_54"] == 0 and g["tar_180"] == 10 and g["tar_250"] == 2
    assert g["tir_70_180"] == 80 and g["titr_70_140"] == 70
    assert g["cv"] == pytest.approx(g["sd"] / g["mean"] * 100)
    assert f.gmi(154, 14, 0.7) == pytest.approx(3.31 + 0.02392 * 154)          # ~= 7.0 %
    assert f.gmi(154, 13, 0.9) is None and f.gmi(154, 20, 0.6) is None
    assert f.glucose_summary([5, 900]) is None                                   # implausible only


def test_merge_intervals_monotony_interval():
    assert f.merge_intervals([(0, 10), (5, 20), (30, 40)]) == 30
    mono, strain = f.monotony_strain([100, 0, 100, 0, 100, 0, 100])
    sd = math.sqrt(sum((x - 400 / 7) ** 2 for x in [100, 0, 100, 0, 100, 0, 100]) / 6)
    assert mono == pytest.approx((400 / 7) / sd) and strain == pytest.approx(400 * mono)
    assert f.monotony_strain([50] * 7) == (None, None)
    assert f.nominal_interval_s([0, 300, 600, 900, 1200]) == 300


def test_sport_mapping():
    assert sport_of("road_biking") == sport_of("Ride") == sport_of("VirtualRide") == "ride"
    assert sport_of("running") == "run" and sport_of("举重训练") == "strength" and sport_of("tennis") == "other"


# --- synthetic hub ----------------------------------------------------------------------

RAW_DDL = """
CREATE TABLE IF NOT EXISTS healthkit_raw_samples(type TEXT NOT NULL,uuid TEXT NOT NULL,part INTEGER NOT NULL,hash TEXT NOT NULL,snapshot TEXT NOT NULL,expected INTEGER NOT NULL,body_json TEXT NOT NULL,ingested_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,PRIMARY KEY(type,uuid,part,hash));
CREATE TABLE IF NOT EXISTS healthkit_raw_tombstones(type TEXT NOT NULL,uuid TEXT NOT NULL,deleted_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,PRIMARY KEY(type,uuid));
CREATE VIEW IF NOT EXISTS healthkit_raw_complete_snapshots AS
SELECT s.type,s.uuid,s.snapshot,MAX(s.rowid) AS committed_sequence FROM healthkit_raw_samples s
WHERE s.part>=0 AND NOT EXISTS(SELECT 1 FROM healthkit_raw_tombstones t WHERE t.type=s.type AND t.uuid=s.uuid)
GROUP BY s.type,s.uuid,s.snapshot HAVING COUNT(DISTINCT s.part)=MAX(s.expected);
"""
SGT = timezone(timedelta(hours=8))


def epoch(day: date, hh: int, mm: int = 0) -> float:
    return datetime(day.year, day.month, day.day, hh, mm, tzinfo=SGT).timestamp()


def hk(con, typ, uid, start, end, *, value=None, category=None, bundle="com.apple.health", snapshot="s1", tz="Asia/Singapore"):
    body = {"typeID": typ, "id": uid, "start": start, "end": end, "value": value, "categoryValue": category,
            "timezone": tz, "source": {"bundle": bundle, "name": bundle, "osVersion": "27"}, "part": 0}
    raw = json.dumps(body, sort_keys=True)
    con.execute("INSERT INTO healthkit_raw_samples(type,uuid,part,hash,snapshot,expected,body_json) VALUES (?,?,?,?,?,?,?)",
                (typ, uid, 0, hashlib.sha256(raw.encode()).hexdigest(), snapshot, 1, raw))


def add_ride(con, rid, day: date, *, minutes=90, watts=200.0, hr=140.0, source="garmin_fit"):
    start = datetime(day.year, day.month, day.day, 0, 0, tzinfo=timezone.utc)
    cur = con.execute(
        "INSERT INTO activities(source_system, source_record_id, activity_type, start_time_utc, start_time_local,"
        " duration_s, distance_m, average_hr_bpm, max_hr_bpm) VALUES (?,?,?,?,?,?,?,?,?)",
        (source, rid, "road_biking", start.isoformat(), f"{day.isoformat()} 08:00:00", minutes * 60.0, 40000.0, hr, 185.0))
    aid = cur.lastrowid
    n = minutes * 60
    stamps = [(start + timedelta(seconds=i)).isoformat() for i in range(n)]
    power = [None if i % 100 == 50 else watts for i in range(n)]                       # periodic 1-s dropouts
    for name, unit, values in (("timestamp", "UTC", stamps), ("heart_rate", "bpm", [hr] * n), ("power", "W", power)):
        con.execute("INSERT INTO activity_streams(activity_id, stream_name, unit, time_basis, values_json) VALUES (?,?,?,?,?)",
                    (aid, name, unit, "aligned_timestamp", json.dumps(values)))
    return aid


@pytest.fixture
def hub(tmp_path: Path):
    db = Database(tmp_path / "hub.sqlite3"); db.initialize()
    con = db.connection
    con.executescript(RAW_DDL)
    start = date(2026, 10, 1)
    for i in range(50):
        day = start + timedelta(days=i)
        con.execute("INSERT INTO wellness_daily(date_local, metric_name, value, unit, source_system) VALUES (?,?,?,?,?)",
                    (day.isoformat(), "restingHR", 50.0 + (i % 3), "bpm", "intervals_icu"))
        con.execute("INSERT INTO wellness_daily(date_local, metric_name, value, unit, source_system) VALUES (?,?,?,?,?)",
                    (day.isoformat(), "steps", 8000.0, "count", "intervals_icu"))
    con.execute("INSERT INTO wellness_daily(date_local, metric_name, value, unit, source_system) VALUES"
                " ('2026-10-05','sleepSecs',99999999,'s','intervals_icu')")                 # implausible
    for i in range(0, 50, 2):
        add_ride(con, f"r{i}", start + timedelta(days=i), watts=200.0 + i)
    add_ride(con, "dup", start, watts=200.0, source="strava_export")                     # same session, other source
    con.execute("INSERT INTO activities(source_system, source_record_id, activity_type, start_time_utc, start_time_local,"
                " duration_s) VALUES ('strava_export','nostream','running','2026-10-02T00:00:00+00:00','2026-10-02 08:00:00',1800)")
    # HealthKit for 2026-11-20 (local): resting HR, steps from two devices, a night of sleep, CGM every 5 min
    d = date(2026, 11, 20)
    hk(con, "HKQuantityTypeIdentifierRestingHeartRate", "a1", epoch(d, 7), epoch(d, 7), value=47.0)
    hk(con, "HKQuantityTypeIdentifierStepCount", "a2", epoch(d, 9), epoch(d, 10), value=6000.0, bundle="iphone")
    hk(con, "HKQuantityTypeIdentifierStepCount", "a3", epoch(d, 9), epoch(d, 10), value=5500.0, bundle="watch")
    hk(con, "HKQuantityTypeIdentifierStepCount", "a4", epoch(d, 15), epoch(d, 16), value=1000.0, bundle="watch")
    prev = d - timedelta(days=1)
    hk(con, "HKCategoryTypeIdentifierSleepAnalysis", "b1", epoch(prev, 23), epoch(d, 2), category=3, bundle="watch")
    hk(con, "HKCategoryTypeIdentifierSleepAnalysis", "b2", epoch(d, 1), epoch(d, 3), category=4, bundle="watch")   # overlaps
    hk(con, "HKCategoryTypeIdentifierSleepAnalysis", "b3", epoch(d, 3), epoch(d, 6), category=5, bundle="watch")
    hk(con, "HKCategoryTypeIdentifierSleepAnalysis", "b4", epoch(d, 6), epoch(d, 7), category=2, bundle="watch")   # awake
    hk(con, "HKCategoryTypeIdentifierSleepAnalysis", "b5", epoch(prev, 22), epoch(d, 7), category=0, bundle="watch")  # in bed
    for k in range(288):
        t = epoch(d, 0) + k * 300
        value = 60.0 if k < 29 else (200.0 if k >= 288 - 29 else 110.0)
        hk(con, "HKQuantityTypeIdentifierBloodGlucose", f"g{k}", t, t, value=value, bundle="com.ottai")
    # an older snapshot of a1 superseded by a newer one, and a deleted sample
    hk(con, "HKQuantityTypeIdentifierRestingHeartRate", "a5", epoch(d, 8), epoch(d, 8), value=99.0, snapshot="old")
    hk(con, "HKQuantityTypeIdentifierRestingHeartRate", "a5", epoch(d, 8), epoch(d, 8), value=49.0, snapshot="new")
    hk(con, "HKQuantityTypeIdentifierRestingHeartRate", "a6", epoch(d, 9), epoch(d, 9), value=30.0)
    con.execute("INSERT INTO healthkit_raw_tombstones(type, uuid) VALUES ('HKQuantityTypeIdentifierRestingHeartRate','a6')")
    con.commit()
    reconcile_new(con)
    yield db, tmp_path
    db.close()


def row(con, sql, args=()):
    cur = con.execute(sql, args)
    names = [c[0] for c in cur.description]
    r = cur.fetchone()
    return None if r is None else dict(zip(names, r))


def test_compute_runs_l2_and_session_features(hub):
    db, _ = hub
    result = compute(db.connection, today=TODAY)
    assert "l2_error" not in result["summary"]
    l2 = result["summary"]["l2"]
    assert l2["sessions"]["sessions"] == 26 and l2["sessions"]["recomputed"] == 26
    assert l2["sessions"]["with_power_stream"] == 25 and l2["sessions"]["stream_parse_errors"] == 0
    con = db.connection
    first = row(con, "SELECT * FROM derived_session_features WHERE date_local='2026-10-01'")
    assert first["sport"] == "ride" and first["stream_source"] == "garmin_fit"
    assert first["power_s"] == 5400                                              # dropouts bridged
    assert first["np_w"] == pytest.approx(200.0) and first["avg_power_w"] == pytest.approx(200.0)
    assert first["decoupling_pct"] == pytest.approx(0.0, abs=1e-9)
    assert json.loads(first["mmp_json"])["1200"] == pytest.approx(200.0)
    assert first["efficiency_factor"] == pytest.approx(200 / 140) and first["ef_basis"] == "np_per_hr"
    assert sum(json.loads(first["zone_s_json"])) == 5400 and first["edwards_trimp"] > 0
    assert first["tss"] is None and first["trimp_banister"] > 0
    nostream = row(con, "SELECT * FROM derived_session_features WHERE date_local='2026-10-02'")
    assert nostream["sport"] == "run" and "no_streams" in json.loads(nostream["flags_json"])


def test_session_features_are_incremental_and_follow_ftp(hub):
    db, _ = hub
    con = db.connection
    compute(con, today=TODAY)
    again = compute(con, today=TODAY)["summary"]["l2"]["sessions"]
    assert again["recomputed"] == 0 and again["unchanged"] == 26
    con.execute("INSERT INTO athlete_settings_history(setting_name, value_json, unit, effective_from, source_system)"
                " VALUES ('ftp_w', '250', 'W', '2026-11-01', 'user')")
    con.commit()
    third = compute(con, today=TODAY)["summary"]["l2"]["sessions"]
    assert third["recomputed"] == 9                                              # sessions on/after 11-01
    late = row(con, "SELECT * FROM derived_session_features WHERE date_local='2026-11-18'")
    assert late["ftp_w"] == 250 and late["intensity_factor"] == pytest.approx(late["np_w"] / 250)
    assert late["tss"] == pytest.approx(5400 * late["np_w"] * late["intensity_factor"] / (250 * 3600) * 100)


def test_daily_health_sources_and_healthkit(hub):
    db, _ = hub
    con = db.connection
    compute(con, today=TODAY)
    d = row(con, "SELECT * FROM derived_daily_health WHERE date_local='2026-11-20'")
    src = json.loads(d["sources_json"])
    assert d["resting_hr"] == pytest.approx(48.0) and src["resting_hr"] == "healthkit:com.apple.health"   # 47, 49; old + deleted ignored
    assert d["steps"] == 6500 and src["steps"] == "healthkit:watch"            # one device, the larger total
    assert d["sleep_s"] == 7 * 3600 and src["sleep_s"] == "healthkit:watch"    # 23:00-06:00 merged, awake/in-bed excluded
    assert d["sleep_deep_s"] == 2 * 3600 and d["sleep_rem_s"] == 3 * 3600
    assert d["glucose_n"] == 288 and d["glucose_coverage"] == pytest.approx(1.0)
    assert d["tbr_70"] == pytest.approx(29 / 288 * 100) and d["tar_180"] == pytest.approx(29 / 288 * 100)
    assert src["glucose"] == "healthkit:com.ottai"
    # daily-health-v4: intervals.icu wellness values are never used (workout reference only)
    iv_only = row(con, "SELECT * FROM derived_daily_health WHERE date_local='2026-10-09'")         # intervals wellness only
    assert iv_only is None or (iv_only["resting_hr"] is None and iv_only["steps"] is None)
    ride_day = row(con, "SELECT * FROM derived_daily_health WHERE date_local='2026-10-05'")
    assert ride_day["resting_hr"] is None and ride_day["steps"] is None and ride_day["sleep_s"] is None
    assert "intervals_icu" not in ride_day["sources_json"]
    loaded = row(con, "SELECT * FROM derived_daily_health WHERE date_local='2026-10-03'")
    assert loaded["sessions"] == 1 and loaded["trimp"] > 0 and loaded["ctl"] > 0


def test_periods_weeks_and_months(hub):
    db, _ = hub
    con = db.connection
    compute(con, today=TODAY)
    weeks = con.execute("SELECT period_start FROM derived_period_summary WHERE period_type='week' ORDER BY 1").fetchall()
    assert weeks[0][0] == "2026-09-28" and weeks[-1][0] == "2026-11-16"         # Monday starts
    w = row(con, "SELECT * FROM derived_period_summary WHERE period_type='week' AND period_start='2026-10-05'")
    assert w["complete"] == 1 and w["sessions"] == 4 and w["monotony"] is not None
    assert json.loads(w["by_sport_json"])["ride"]["sessions"] == 4
    oct_ = row(con, "SELECT * FROM derived_period_summary WHERE period_type='month' AND period_start='2026-10-01'")
    assert oct_["period_end"] == "2026-10-31" and oct_["sessions"] == 17 and oct_["resting_hr_mean"] is None
    nov = row(con, "SELECT * FROM derived_period_summary WHERE period_type='month' AND period_start='2026-11-01'")
    assert nov["complete"] == 0 and nov["days_elapsed"] == 22 and nov["glucose_days"] == 1
    assert nov["glucose_coverage"] == pytest.approx(1 / 22) and nov["gmi"] is None
    assert json.loads(nov["mmp_json"])["1200"] == pytest.approx(248.0)          # best session in November


def test_api_endpoints(hub):
    db, tmp_path = hub
    app = create_app(tmp_path / "hub.sqlite3", read_token=READ)
    client = TestClient(app)
    auth = {"Authorization": f"Bearer {READ}"}
    assert client.get("/api/analytics/daily").status_code == 401
    assert client.get("/api/analytics/daily", headers=auth).status_code == 503
    compute(db.connection, today=TODAY)
    daily = client.get("/api/analytics/daily?days=400", headers=auth).json()
    assert daily["algorithm"] == "daily-health-v4" and daily["references"]
    by_day = {i["date_local"]: i for i in daily["items"]}
    assert daily["items"][-1]["date_local"] == "2026-11-22"                    # rest days keep a row (load series)
    assert by_day["2026-11-20"]["sources"]["steps"] == "healthkit:watch"
    assert "params_hash" not in daily["items"][-1]
    sessions = client.get("/api/analytics/sessions?days=3660&sport=ride", headers=auth).json()
    assert len(sessions["items"]) == 25 and all(s["sport"] == "ride" for s in sessions["items"])
    assert isinstance(sessions["items"][0]["mmp"], dict) and isinstance(sessions["items"][0]["zone_s"], list)
    weeks = client.get("/api/analytics/periods?period=week&limit=4", headers=auth).json()
    assert len(weeks["items"]) == 4 and weeks["items"][-1]["complete"] is False
    assert client.get("/api/analytics/periods?period=year", headers=auth).status_code == 422
    app.state.database.close()


def test_l2_failure_does_not_break_load(hub, monkeypatch):
    db, _ = hub
    import app.hubanalytics.l2 as l2mod
    monkeypatch.setattr(l2mod, "build_daily", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("boom")))
    result = compute(db.connection, today=TODAY)
    assert result["summary"]["l2_error"] == "RuntimeError"
    assert db.connection.execute("SELECT COUNT(*) FROM derived_daily_load").fetchone()[0] > 0
    # the failed L2 transaction left nothing half-written
    assert db.connection.execute("SELECT COUNT(*) FROM derived_session_features").fetchone()[0] == 0


def test_archive_exports_derived_csvs_without_glucose(hub):
    db, _ = hub
    compute(db.connection, today=TODAY)
    out = normalized_exports(db.connection)
    for rel in ("derived/daily-summary.csv", "derived/session-features.csv", "derived/weekly-summary.csv",
                "derived/monthly-summary.csv"):
        assert rel in out
    daily = out["derived/daily-summary.csv"].decode()
    assert daily.splitlines()[0].startswith("date_local,sessions,trimp")
    assert "glucose" not in daily and "tir_" not in daily
    assert "glucose" not in out["derived/monthly-summary.csv"].decode()


def test_daily_health_source_rules_from_real_upload(hub):
    """Rules found on the first real upload (2026-11-22)."""
    db, _ = hub
    con = db.connection
    d = date(2026, 11, 21)
    apple, garmin = "com.apple.health.A9E1AAAA-7CF4-4029-A51E-DDEDBE4E37C8", "com.garmin.connect.mobile"
    hk(con, "HKQuantityTypeIdentifierRestingHeartRate", "r1", epoch(d, 0), epoch(d, 0), value=108.0, bundle=garmin)
    hk(con, "HKQuantityTypeIdentifierRestingHeartRate", "r2", epoch(d, 0, 2), epoch(d, 23, 56), value=62.0, bundle=apple)
    prev = d - timedelta(days=1)
    hk(con, "HKCategoryTypeIdentifierSleepAnalysis", "s1", epoch(prev, 23), epoch(d, 3), category=3, bundle=apple)
    hk(con, "HKCategoryTypeIdentifierSleepAnalysis", "s2", epoch(d, 3), epoch(d, 6), category=4, bundle=apple)
    hk(con, "HKCategoryTypeIdentifierSleepAnalysis", "s3", epoch(prev, 22), epoch(d, 7), category=1,
       bundle="com.tantsissa.AutoSleep")                                   # longer, but an estimate without stages
    con.commit()
    compute(con, today=TODAY)
    row = con.execute("SELECT resting_hr, sleep_s, sleep_deep_s, sources_json FROM derived_daily_health"
                      " WHERE date_local='2026-11-21'").fetchone()
    sources = json.loads(row[3])
    assert row[0] == 62.0 and sources["resting_hr"] == "healthkit:" + apple
    assert row[1] == 7 * 3600 and row[2] == 3 * 3600 and sources["sleep_s"] == "healthkit:" + apple
    # Garmin alone is still excluded: no resting HR rather than a workout value
    hk(con, "HKQuantityTypeIdentifierRestingHeartRate", "r3", epoch(TODAY, 0), epoch(TODAY, 0), value=95.0, bundle=garmin)
    con.commit()
    compute(con, today=TODAY)
    only_garmin = con.execute("SELECT resting_hr FROM derived_daily_health WHERE date_local='2026-11-22'").fetchone()
    assert only_garmin is None or only_garmin[0] is None


def test_healthkit_baselines_are_a_separate_series(hub):
    db, _ = hub
    con = db.connection
    apple = "com.apple.health.A9E1AAAA-7CF4-4029-A51E-DDEDBE4E37C8"
    for i in range(30):
        d = TODAY - timedelta(days=29 - i)
        value = 60.0 + (i % 3) if i < 23 else 70.0                               # clear rise in the last 7 days
        hk(con, "HKQuantityTypeIdentifierRestingHeartRate", f"b{i}", epoch(d, 0, 5), epoch(d, 23, 50), value=value, bundle=apple)
    con.commit()
    summary = compute(con, today=TODAY)["summary"]["l2"]["daily"]
    assert summary["healthkit_baselines_assessed"]["restingHR"] > 0
    last = con.execute("SELECT state, value FROM derived_daily_baseline WHERE metric='restingHR' AND source_system='healthkit_apple'"
                       " ORDER BY date_local DESC LIMIT 1").fetchone()
    assert last == ("above", 70.0)
    # the intervals.icu series is untouched and separate
    assert con.execute("SELECT COUNT(*) FROM derived_daily_baseline WHERE metric='restingHR' AND source_system='intervals_icu'").fetchone()[0] > 0
    # readers (AI tools, coach context) use the Apple series whenever it exists
    from app.knowledge.tools import TOOLS, ToolContext
    items = TOOLS["get_baseline"].fn(con, {"metric": "restingHR", "days": 3}, ToolContext(TODAY, None))["items"]
    assert items[-1]["value"] == 70.0 and items[-1]["position"] == "above"


def test_cgm_first_24h_after_sensor_start_is_flagged(hub):
    db, _ = hub
    con = db.connection
    first = date(2026, 11, 10)
    # sensor 1: 11-10 00:00 .. 11-12 00:00; gap of 4 h; sensor 2 starts 11-12 04:00 and runs to 11-14
    t = epoch(first, 0)
    k = 0
    while t < epoch(date(2026, 11, 14), 0):
        if not (epoch(date(2026, 11, 12), 0) <= t < epoch(date(2026, 11, 12), 4)):
            hk(con, "HKQuantityTypeIdentifierBloodGlucose", f"cg{k}", t, t, value=100.0, bundle="com.ottai.tag")
            k += 1
        t += 300
    con.commit()
    compute(con, today=TODAY)
    flags = {d: json.loads(src).get("glucose_flags") for d, src in con.execute(
        "SELECT date_local, sources_json FROM derived_daily_health WHERE date_local BETWEEN '2026-11-10' AND '2026-11-13'")}
    assert flags["2026-11-10"] == ["first_24h_after_sensor_start"]
    assert flags["2026-11-11"] is None                       # more than 24 h after the first start
    assert flags["2026-11-12"] == ["first_24h_after_sensor_start"] and flags["2026-11-13"] == ["first_24h_after_sensor_start"]
    cov = con.execute("SELECT glucose_coverage FROM derived_daily_health WHERE date_local='2026-11-12'").fetchone()[0]
    assert cov == pytest.approx(240 / 288)                   # the gap still counts against coverage


def test_session_streams_endpoint(hub):
    db, tmp_path = hub
    compute(db.connection, today=TODAY)
    app = create_app(tmp_path / "hub.sqlite3", read_token=READ)
    client = TestClient(app)
    auth = {"Authorization": f"Bearer {READ}"}
    aid = row(db.connection, "SELECT activity_id FROM derived_session_features WHERE date_local='2026-10-01'")["activity_id"]
    assert client.get(f"/api/analytics/sessions/{aid}/streams").status_code == 401
    r = client.get(f"/api/analytics/sessions/{aid}/streams?points=100", headers=auth).json()
    assert r["step_s"] == 54 and len(r["t"]) == len(r["hr"]) == len(r["power"]) == 100
    assert r["t"][:2] == [0, 54] and r["moving_s"] == 5400
    assert set(r["hr"]) == {140.0} and set(r["power"]) == {200.0}             # 1-s dropouts bridged, as in L2
    assert r["speed_kmh"] == [] and "start_time_utc" not in r and "reason" not in r
    nostream = row(db.connection, "SELECT activity_id FROM derived_session_features WHERE date_local='2026-10-02'")["activity_id"]
    assert client.get(f"/api/analytics/sessions/{nostream}/streams", headers=auth).json()["reason"] == "no_streams"
    assert client.get("/api/analytics/sessions/999999/streams", headers=auth).status_code == 404
    assert client.get(f"/api/analytics/sessions/{aid}/streams?points=5", headers=auth).status_code == 422
    app.state.database.close()


def test_session_streams_include_glucose_on_the_same_axis(hub):
    db, tmp_path = hub
    con = db.connection
    add_ride(con, "cgm-ride", date(2026, 11, 20), minutes=60)     # 00:00-01:00 UTC = 08:00-09:00 SGT
    con.commit()
    reconcile_new(con)
    compute(con, today=TODAY)
    app = create_app(tmp_path / "hub.sqlite3", read_token=READ)
    client = TestClient(app)
    auth = {"Authorization": f"Bearer {READ}"}
    aid = row(con, "SELECT activity_id FROM derived_session_features WHERE date_local='2026-11-20'")["activity_id"]
    r = client.get(f"/api/analytics/sessions/{aid}/streams?points=60", headers=auth).json()
    assert r["step_s"] == 60 and len(r["glucose"]) == len(r["t"]) == 60
    assert sum(v is not None for v in r["glucose"]) == 12 and set(v for v in r["glucose"] if v) == {110}
    g = r["glucose_summary"]
    assert g["n_during"] == 12 and g["start"] == g["end"] == g["min_during"] == 110
    assert g["pre_30min_mean"] == 110 and g["post_2h_min"] == 110 and g["post_2h_n"] == 24
    other = row(con, "SELECT activity_id FROM derived_session_features WHERE date_local='2026-10-01'")["activity_id"]
    assert client.get(f"/api/analytics/sessions/{other}/streams", headers=auth).json()["glucose_summary"] is None
    app.state.database.close()


APPLE = "com.apple.health.A9E1AAAA-7CF4-4029-A51E-DDEDBE4E37C8"


def test_sleep_detail_from_raw_samples(hub):
    """Onset/offset, WASO, efficiency and sleeping HR are computed from raw sleep + heart-rate samples."""
    db, _ = hub
    con = db.connection
    d = date(2026, 11, 21)
    prev = d - timedelta(days=1)
    sleep = "HKCategoryTypeIdentifierSleepAnalysis"
    hk(con, sleep, "n0", epoch(prev, 22), epoch(d, 7), category=0, bundle=APPLE)          # in bed 9 h
    hk(con, sleep, "n1", epoch(prev, 23), epoch(d, 2), category=3, bundle=APPLE)
    hk(con, sleep, "n2", epoch(d, 2), epoch(d, 2, 30), category=2, bundle=APPLE)          # awake 30 min
    hk(con, sleep, "n3", epoch(d, 2, 30), epoch(d, 6), category=4, bundle=APPLE)
    hk(con, sleep, "n4", epoch(d, 14), epoch(d, 14, 20), category=3, bundle=APPLE)        # nap: counted in total only
    for k in range(0, 7 * 60, 10):                                                        # HR every 10 min 23:00-06:00
        t = epoch(prev, 23) + k * 60
        hk(con, "HKQuantityTypeIdentifierHeartRate", f"h{k}", t, t, value=44.0 if k == 240 else 52.0, bundle=APPLE)
    hk(con, "HKQuantityTypeIdentifierHeartRate", "hx", epoch(d, 2, 10), epoch(d, 2, 10), value=90.0, bundle=APPLE)  # awake
    hk(con, "HKQuantityTypeIdentifierHeartRate", "hg", epoch(d, 3), epoch(d, 3), value=30.0, bundle="com.garmin.connect.mobile")
    hk(con, "HKQuantityTypeIdentifierVO2Max", "v1", epoch(d, 9), epoch(d, 9), value=58.0, bundle="com.garmin.connect.mobile")
    con.commit()
    compute(con, today=TODAY)
    r = row(con, "SELECT * FROM derived_daily_health WHERE date_local='2026-11-21'")
    src = json.loads(r["sources_json"])
    assert r["sleep_s"] == pytest.approx(6.5 * 3600 + 20 * 60)                  # 6.5 h night + 20 min nap
    assert r["sleep_onset_min"] == -60 and r["sleep_offset_min"] == 360         # 23:00 -> 06:00
    assert r["sleep_waso_s"] == pytest.approx(30 * 60)
    assert r["sleep_in_bed_s"] == pytest.approx(9 * 3600)
    assert r["sleep_efficiency"] == pytest.approx(6.5 / 9, abs=1e-4)
    assert r["sleeping_hr"] == pytest.approx((52.0 * 38 + 44.0) / 39, abs=0.1)  # awake 90 and Garmin 30 excluded
    assert r["sleeping_hr_min"] == 44.0 and src["sleeping_hr"] == "healthkit:" + APPLE + "+heart_rate"
    assert r["vo2max"] is None                                                   # Apple's own estimate only
    assert r["sleep_sri"] is None                                                # fewer than 7 nights


def test_sleep_regularity_index(hub):
    db, _ = hub
    con = db.connection
    sleep = "HKCategoryTypeIdentifierSleepAnalysis"
    last = date(2026, 11, 15)
    for i in range(8):
        d = last - timedelta(days=7 - i)
        prev = d - timedelta(days=1)
        shift = 3 if d == last else 0                                            # the last night 3 h later
        hk(con, sleep, f"sri{i}", epoch(prev, 23) + shift * 3600, epoch(d, 7) + shift * 3600, category=3, bundle=APPLE)
    con.commit()
    compute(con, today=TODAY)
    sri = dict(con.execute("SELECT date_local, sleep_sri FROM derived_daily_health WHERE sleep_sri IS NOT NULL").fetchall())
    assert sri["2026-11-14"] == pytest.approx(100.0)                             # 7 identical nights
    # the last pair of days differs for 3 h at both ends: 360 of 8640 minute pairs disagree
    assert sri["2026-11-15"] == pytest.approx(-100 + 200 * (8640 - 360) / 8640, abs=0.1)
    assert "2026-11-13" not in sri                                               # only 6 recorded nights before it

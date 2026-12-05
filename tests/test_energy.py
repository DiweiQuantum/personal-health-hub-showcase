from __future__ import annotations

import json
import math
import sqlite3
from datetime import date, timedelta

import pytest
from fastapi import Depends, FastAPI, Header, HTTPException
from fastapi.testclient import TestClient

from app.healthkit.raw import MIGRATION
from app.hubanalytics import energy, jobs, l2, scores
from app.hubanalytics.hk_workouts import WORKOUT_TYPE

DAY = date(2026, 11, 20)
DAY_STR = DAY.isoformat()
LO, HI = energy._span(DAY, energy.DEFAULT_TZ)


@pytest.fixture(autouse=True)
def quarter_hour_slots(monkeypatch):
    """These cases are written in 15-minute slots; the 5-minute default is covered in test_slots_5min.py."""
    monkeypatch.setattr(energy.tension_model, "SLOT_S", 900)


def make_db(path=":memory:"):
    con = sqlite3.connect(path, check_same_thread=False)
    con.executescript(MIGRATION)
    jobs.ensure_tables(con)
    l2.ensure_tables(con)
    con.execute(scores.DDL)
    con.execute(scores.DDL.replace("derived_scores(", "derived_scores_v2("))
    return con


def score(con, value, table="derived_scores_v2"):
    con.execute(f"INSERT INTO {table} VALUES (?,?,?,?,?,?,?,?,?,?)",
                (DAY_STR, "recovery", value, 1, "[]", "[]", None, "test", "test", "test"))


def health(con, seconds: float | None = 28800, efficiency: float | None = .875,
           offset: float | None = None, recovery: float | None = 80):
    con.execute("""INSERT INTO derived_daily_health
                   (date_local,sleep_s,sleep_efficiency,sleep_offset_min,sessions,sources_json,params_hash,algorithm_version,computed_at)
                   VALUES (?,?,?,?,?,?,?,?,?)""", (DAY_STR, seconds, efficiency, offset, 0, "{}", "test", "test", "test"))
    score(con, recovery)


def baseline(con, bpm=60, day=DAY_STR, source="healthkit_apple"):
    con.execute("INSERT INTO derived_daily_baseline VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                ("restingHR", source, day, bpm, None, math.log(bpm), None, 14, 4, None, "within", "test", "test", "test"))


def tension_history(con, resting=60, days=14):
    """Earlier days with Apple resting HR: the personal baseline body tension needs."""
    for i in range(1, days + 1):
        con.execute("""INSERT INTO derived_daily_health(date_local,resting_hr,sessions,sources_json,params_hash,algorithm_version,computed_at)
                       VALUES (?,?,0,?,'test','test','test')""",
                    ((DAY - timedelta(days=i)).isoformat(), resting, json.dumps({"resting_hr": "healthkit:com.apple.health.test"})))


def raw(con, typ, uid, *, snapshot="v1", part=0, expected=1, **body):
    body.setdefault("source", {"bundle": "com.apple.health.test"})
    con.execute("INSERT INTO healthkit_raw_samples(type,uuid,part,hash,snapshot,expected,body_json) VALUES (?,?,?,?,?,?,?)",
                (typ, uid, part, f"{snapshot}.{part}", snapshot, expected, json.dumps(body)))


def workout(con, start, duration, trimp):
    # Insert through the actual session table schema, supply neutral values for non-input fields.
    data = {"date_local": DAY_STR, "start_time_utc": start, "duration_s": duration, "trimp_banister": trimp}
    cols = [r[1] for r in con.execute("PRAGMA table_info(derived_session_features)") if r[1] in data or (r[3] and not r[5])]
    con.execute(f"INSERT INTO derived_session_features ({','.join(cols)}) VALUES ({','.join('?' for _ in cols)})",
                tuple(data.get(c, 0) for c in cols))


def test_density_real_schema_threshold_and_dst_day():
    con = make_db()
    for i in range(47):
        raw(con, energy.HK_HR, str(i), start=LO + i * 900, value=60)
    below = energy.density_report(con, DAY)
    assert below["selected_step_min"] == 60
    assert below["hourly_supported"] is True
    raw(con, energy.HK_HR, "final", start=LO + 47 * 900, value=60)
    exact = energy.density_report(con, DAY)
    assert exact["selected_step_min"] == 15
    assert exact["signals"]["hr"]["quarter"] == {"observed": 48, "total": 96, "ratio": .5, "longest_empty_bins": 48}
    dst = energy.density_report(con, date(2026, 11, 1), "America/New_York")
    assert dst["signals"]["hr"]["hour"]["total"] == 25


def test_raw_latest_complete_typed_tombstones_and_hkt_boundary():
    con = make_db()
    raw(con, energy.HK_HR, "shared", start=LO, value=60)
    raw(con, energy.HK_HR, "shared", snapshot="new", expected=2, start=LO + 900, value=65)
    raw(con, energy.HK_HRV, "shared", start=HI - 1, value=45)
    raw(con, energy.HK_HR, "deleted", start=LO + 1800, value=65)
    raw(con, energy.HK_HR, "outside", start=HI, value=60)
    con.execute("INSERT INTO healthkit_raw_tombstones(type,uuid) VALUES (?,?)", (energy.HK_HR, "deleted"))
    assert energy._raw_days(con, DAY, DAY, energy.DEFAULT_TZ)[DAY].points["hr"] == [(LO, 60)]
    raw(con, energy.HK_HR, "shared", snapshot="new", part=1, expected=2)
    raw(con, energy.HK_HR, "rel", start=LO, pointTimeBasis="secondsSinceSampleStart", points=[{"time": 2222, "value": 65}])
    grouped = energy._raw_days(con, DAY, DAY + timedelta(days=1), energy.DEFAULT_TZ)
    assert sorted(grouped[DAY].points["hr"]) == [(LO + 900, 65), (LO + 2222, 65)]
    assert grouped[DAY].points["hrv"] == [(HI - 1, 45)]
    assert grouped[DAY + timedelta(days=1)].points["hr"] == [(HI, 60)]


def test_wake_units_partial_and_v2_null_precedence():
    con = make_db()
    health(con, seconds=4 * 3600, efficiency=.75, recovery=None)
    score(con, 90, table="derived_scores")
    estimated = energy.build_day(con, DAY)
    assert estimated["wake_value"] == pytest.approx((50 * .25 + 75 * .20) / .45, abs=.01)
    assert estimated["wake_missing"] == ["recovery"]
    assert estimated["wake_at"] is None
    con.execute("DELETE FROM derived_scores_v2")
    assert energy.build_day(con, DAY)["wake_value"] == 77


def test_no_samples_never_invents_current_or_wake():
    con = make_db()
    answer = energy.build_day(con, DAY)
    assert answer["series"] == []
    assert answer["current_value"] is answer["wake_value"] is answer["as_of"] is None
    assert {"heart_rate_missing", "verified_resting_hr_baseline", "sleep_duration", "no_usable_series"} <= set(answer["missing_reasons"])
    health(con, offset=180)
    rebuilt = energy.build_day(con, DAY)
    assert rebuilt["wake_value"] is not None
    assert rebuilt["current_value"] is rebuilt["as_of"] is None


def test_baseline_prefers_valid_prior_apple_over_vendor_or_null():
    con = make_db()
    baseline(con, 95, source="intervals_icu")
    baseline(con, 63, day=(DAY - timedelta(days=29)).isoformat())
    assert energy._verified_resting_baseline(con, DAY) is None
    baseline(con, 60, day=(DAY - timedelta(days=1)).isoformat())
    baseline(con)
    con.execute("UPDATE derived_daily_baseline SET baseline_median_ln=NULL WHERE source_system='healthkit_apple' AND date_local=?", (DAY_STR,))
    assert energy._verified_resting_baseline(con, DAY) == pytest.approx(60)


def test_sleep_recharges_across_midnight_and_never_counts_awake_asleep_or_duplicates():
    con = make_db()
    health(con, offset=180)
    baseline(con)
    tension_history(con)
    raw(con, energy.HK_SLEEP, "main", start=LO - 7200, end=LO + 10800, categoryValue=3)
    raw(con, energy.HK_SLEEP, "duplicate", start=LO + 3600, end=LO + 7200, categoryValue=4)
    raw(con, energy.HK_SLEEP, "awake", start=LO + 10800, end=LO + 14400, categoryValue=2)
    raw(con, energy.HK_HR, "sleepinghr", start=LO + 3700, value=100)
    raw(con, energy.HK_HR, "quiet", start=LO + 5 * 3600 + 42, value=60)
    payload = energy.build_day(con, DAY)
    assert payload["coverage"]["raw_density"]["sleep"]["samples"] == 3
    # one quarter hour asleep at 100 bpm counts at the floor intensity: 5.25 less half of 0.44
    assert payload["recharge"] == {"sleep": 5.03, "rest": .3}          # and one fully relaxed quarter hour awake
    assert payload["depletion"] == {"stress": 0.0, "exercise": 0.0}
    assert payload["series"][2]["value"] > payload["series"][0]["value"]
    assert energy._epoch(payload["as_of"]) == LO + 5 * 3600 + 42
    assert payload["current_value"] == pytest.approx(payload["wake_value"] + .3)


def test_exercise_is_clock_timed_without_double_stress_or_kcal_proxy():
    con = make_db()
    health(con)
    baseline(con)
    tension_history(con)
    workout(con, energy._iso(LO + 3600), 3600, 40)
    raw(con, energy.HK_HR, "inside", start=LO + 3600 + 12, value=180)
    raw(con, energy.HK_ENERGY, "kcal", start=LO + 5 * 3600, value=500)
    raw(con, energy.HK_HR, "outside", start=LO + 8 * 3600 + 23, value=120)
    result = energy.build_day(con, DAY)
    # load 40: 0.23 each while exercising plus the recovery tail of 0.05 each, almost all paid out six hours later
    assert result["depletion"] == {"exercise": 11.18, "stress": 1.5}     # full stress for one quarter hour
    assert [r["slot"] for r in result["events"]] == [1]
    assert [energy._epoch(r["time"]) for r in result["series"]] == [LO + 3600, LO + 8 * 3600]
    assert energy._epoch(result["as_of"]) == LO + 8 * 3600 + 23


def test_midnight_workout_and_missing_timed_load():
    con = make_db()
    health(con)
    workout(con, energy._iso(LO - 1800), 3600, 40)
    workout(con, energy._iso(LO + 7200), 1800, None)
    con.execute("INSERT INTO derived_daily_load VALUES (?,?,?,?,?,?,?,?,?,?)", (DAY_STR, 2, 1, 50, 0, 0, 0, "v1", "hash", "ts"))
    result = energy.build_day(con, DAY)
    assert result["depletion"]["exercise"] == 5.17      # half the load after midnight, and half an hour of its tail
    assert energy._epoch(result["as_of"]) == LO + 1800
    assert {"workout_trimp_missing", "daily_trimp_not_fully_timed"} <= set(result["missing_reasons"])


def test_hk_only_workout_reuses_canonical_load_params_and_is_not_double_counted():
    con = make_db()
    health(con)
    baseline(con)
    tension_history(con)
    workout(con, energy._iso(LO + 3600), 3600, 40)
    con.execute("INSERT INTO derived_runs (job,computed_at,params_json,summary_json) VALUES (?,?,?,?)",
                ("hubanalytics", "test", json.dumps({"load": {"hr_rest": 60, "hr_max": 180, "k": 1.92}}), "{}"))
    for i, hr in enumerate((160, 100)):
        start = LO + (1 + 3 * i) * 3600
        raw(con, WORKOUT_TYPE, f"workout-{i}", start=start, end=start + 3600,
            attributes={"durationSeconds": 3600, "HKQuantityTypeIdentifierHeartRate.average": hr})
    for i in range(96):
        raw(con, energy.HK_HR, str(i), start=LO + i * 900, value=60)
    result = energy.build_day(con, DAY)
    assert result["step_min"] == 15
    assert len(result["events"]) == 2
    assert result["events"][0]["delta"] == pytest.approx(-11.2, abs=.05)
    assert result["events"][1]["delta"] < 0
    assert result["depletion"]["exercise"] == pytest.approx(-sum(e["delta"] for e in result["events"]), abs=.01)


@pytest.mark.parametrize("recovery,bpm,initial,current,clip", [(0, 180, 5, 5, 1.5), (100, 60, 100, 100, -.3)])
def test_clipping_reconciles_with_ledger(recovery, bpm, initial, current, clip):
    con = make_db()
    health(con, seconds=None, efficiency=None, recovery=recovery)
    baseline(con)
    tension_history(con)
    raw(con, energy.HK_HR, "one", start=LO + 120, value=bpm)
    result = energy.build_day(con, DAY)
    assert result["initial_value"] == initial
    assert result["current_value"] == current
    assert result["clipping_adjustment"] == clip
    assert current == pytest.approx(initial + sum(result["recharge"].values()) - sum(result["depletion"].values()) + clip)


def test_recompute_cached_payload_idempotent_and_preserves_other_versions():
    con = make_db()
    health(con)
    baseline(con)
    raw(con, energy.HK_HR, "one", start=LO + 100, value=60)
    first = energy.recompute_energy(con, DAY, DAY)
    payload = energy.read_energy(con, DAY)
    con.execute("INSERT INTO derived_daily_energy VALUES (?,?,?,?,?,?)", (DAY_STR, energy.DEFAULT_TZ, "old", "{}", "test", "test"))
    second = energy.recompute_energy(con, DAY, DAY)
    assert first == second
    assert payload == energy.read_energy(con, DAY)
    assert con.execute("SELECT count(*) FROM derived_daily_energy").fetchone()[0] == 2


def test_registrar_auth_empty_and_bad_dates_without_db_writes():
    con = make_db()
    def require_auth(authorization: str | None = Header(None)):
        if authorization != "Bearer synthetic":
            raise HTTPException(status_code=401)
    app = FastAPI()
    energy.register_energy_routes(app, con, [Depends(require_auth)])
    client = TestClient(app)
    url = "/api/analytics/energy"
    hdr = {"Authorization": "Bearer synthetic"}
    assert client.get(url, params={"date": DAY_STR}).status_code == 401
    con.execute("PRAGMA query_only=ON")
    missing = client.get(url, params={"date": DAY_STR}, headers=hdr)
    assert missing.status_code == 200
    assert missing.json()["missing_reasons"] == ["energy_not_computed"]
    assert missing.json()["current_value"] is None
    for text in ("2026-02-30", "20261120", "9999-12-31", "0001-01-01"):
        assert client.get(url, params={"date": text}, headers=hdr).status_code == 422


def test_audit_builds_and_pairs_last_next_day_without_writing_snapshot(tmp_path):
    import runpy
    from pathlib import Path

    audit = runpy.run_path(str(Path(__file__).resolve().parents[1] / "scripts" / "energy_audit.py"))["audit"]
    path = tmp_path / "private # committable copy.db"
    con = make_db(path)
    health(con, offset=180)
    baseline(con)
    raw(con, energy.HK_HR, "only", start=LO + 72000, value=70)
    con.execute("CREATE TABLE subjective_checkin (date_local TEXT, feel INTEGER)")
    con.execute("INSERT INTO subjective_checkin VALUES (?,?)", ((DAY + timedelta(days=1)).isoformat(), 4))
    con.commit()
    con.close()
    before = path.read_bytes()
    report = audit(path, DAY, days=1)
    assert report["density"]["hour_below_threshold"] == 1
    assert report["density"]["signals"]["hr"]["samples_per_day"]["median"] == 1
    assert report["comparison"]["wake_vs_next_day_checkin"]["n"] == 1
    assert report["comparison"]["wake_vs_next_day_checkin"]["pearson_r"] is None
    assert path.read_bytes() == before

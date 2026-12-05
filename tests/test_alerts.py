import json
import sqlite3
import sys
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

import pytest

from app.hubanalytics import alerts as A

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import alert_push  # noqa: E402
import fueling_alerts_audit  # noqa: E402

D = date(2026, 3, 31)
APPLE = json.dumps({"hrv_sdnn_ms": "healthkit:com.apple.health.watch"})


def rows(days=60):
    return {D - timedelta(days=i): {"sessions": 0, "resting_hr": 52 + i % 3, "hrv_sdnn_ms": 60 + i % 5,
                                    "respiration_rpm": 14 + 0.2 * (i % 3), "sources_json": APPLE} for i in range(days)}


def temps(days=60):
    return {D - timedelta(days=i): 35.0 + 0.05 * (i % 3) for i in range(days)}


def sick(r, day, **changes):
    r[day].update({"resting_hr": 66, "hrv_sdnn_ms": 30, **changes})


def test_single_deviation_does_not_alert():
    for change in ({"resting_hr": 70}, {"hrv_sdnn_ms": 25}, {"respiration_rpm": 19}):
        r = rows()
        r[D].update(change)
        r[D - timedelta(days=1)].update(change)
        got = A.evaluate(D, r, temps())
        assert got["flags"] == 1 and got["status"] == "ok"


def test_two_deviations_alert_and_levels():
    r = rows()
    sick(r, D)
    got = A.evaluate(D, r, temps())
    assert got["flags"] == 2 and got["marked"] and not got["persistent"] and got["status"] == "attention"
    sick(r, D - timedelta(days=1))
    got = A.evaluate(D, r, temps())
    assert got["persistent"] and got["status"] == "warning" and len(got["reasons"]) == 2
    assert A.level_of(2, False, False) is None and A.level_of(2, True, False) == "attention"
    assert A.level_of(3, True, False) == "warning" and A.level_of(1, True, True) is None


def test_temperature_and_non_apple_hrv():
    r, t = rows(), temps()
    t[D] = 36.2
    r[D]["respiration_rpm"] = 19
    got = A.evaluate(D, r, t)
    assert {m["name"] for m in got["metrics"] if m["flagged"]} == {"respiration", "wrist_temp"}
    r[D]["sources_json"] = json.dumps({"hrv_sdnn_ms": "intervals_icu"})
    assert A.evaluate(D, r, t)["missing"]["hrv"] == "no_value"


def test_exercise_days_count_and_missing_data_degrades():
    r = rows()
    sick(r, D, sessions=1)
    got = A.evaluate(D, r, {})                                  # +13 bpm clears the training-day bar too
    assert got["missing"] == {"wrist_temp": "no_value"} and got["flags"] == 2 and got["status"] == "attention"
    # ride days belong to the baseline too: a month of training still gives a resting-HR baseline
    for i in range(1, 40):
        r[D - timedelta(days=i)]["sessions"] = 1
    got = A.evaluate(D, r, {})
    assert next(m for m in got["metrics"] if m["name"] == "resting_hr")["baseline_n"] == 28
    r[D].update(resting_hr=None, respiration_rpm=None, hrv_sdnn_ms=None)
    assert A.evaluate(D, r, {})["status"] == "insufficient_data"
    assert A.evaluate(D, rows(10), {})["status"] == "insufficient_data"


def make_db(path, r):
    con = sqlite3.connect(path)
    con.execute("CREATE TABLE derived_daily_health(date_local TEXT, sessions INTEGER, resting_hr REAL,"
                " hrv_sdnn_ms REAL, respiration_rpm REAL, sources_json TEXT)")
    con.executemany("INSERT INTO derived_daily_health VALUES (?,?,?,?,?,?)",
                    [(d.isoformat(), v["sessions"], v["resting_hr"], v["hrv_sdnn_ms"], v["respiration_rpm"],
                      v["sources_json"]) for d, v in r.items()])
    con.commit()
    con.close()


def update(path, day, **values):
    con = sqlite3.connect(path)
    for k, v in values.items():
        con.execute(f"UPDATE derived_daily_health SET {k}=? WHERE date_local=?", (v, day.isoformat()))
    con.commit()
    con.close()


def test_push_once_per_episode(tmp_path):
    r = rows(60)
    for day in (D + timedelta(days=i) for i in range(1, 12)):
        r[day] = dict(r[D - timedelta(days=3)])
    path = tmp_path / "a.sqlite3"
    make_db(path, r)
    bad = {"resting_hr": 66, "hrv_sdnn_ms": 30}
    assert alert_push.run(path, D) == ""
    update(path, D, **bad)
    assert "诊断" in alert_push.run(path, D, dry_run=True)
    first = alert_push.run(path, D)
    assert "注意" in first and "静息心率" in first
    assert alert_push.run(path, D) == ""                                  # same day
    for i in (1, 2, 3, 4, 5):                                            # continuing, escalating
        update(path, D + timedelta(days=i), **bad)
        assert alert_push.run(path, D + timedelta(days=i)) == ""
    assert alert_push.run(path, D + timedelta(days=7)) == ""              # stale: nothing active
    update(path, D + timedelta(days=11), **bad)
    assert alert_push.run(path, D + timedelta(days=11)) != ""             # a new episode


def test_active_alert_cleared_by_an_ok_day():
    items = [{"date": (D - timedelta(days=1)).isoformat(), "status": "warning", "reasons": []}]
    assert A.active_alert(items, D)["level"] == "warning"
    assert A.active_alert(items + [{"date": D.isoformat(), "status": "ok", "reasons": []}], D) is None
    assert A.active_alert(items + [{"date": D.isoformat(), "status": "insufficient_data", "reasons": []}], D)
    assert A.active_alert(items, D + timedelta(days=1)) is None


def test_wrist_temperature_from_raw_samples():
    con = sqlite3.connect(":memory:")
    con.execute("CREATE TABLE healthkit_raw_complete_snapshots(type TEXT, uuid TEXT, snapshot TEXT, committed_sequence INTEGER)")
    con.execute("CREATE TABLE healthkit_raw_samples(type TEXT, uuid TEXT, snapshot TEXT, part INTEGER, body_json TEXT)")
    end = datetime(2026, 3, 30, 23, 0, tzinfo=timezone.utc).timestamp()      # 31st in HKT
    for uuid, value in (("a", 35.0), ("b", 35.4), ("c", 99.0)):
        con.execute("INSERT INTO healthkit_raw_complete_snapshots VALUES (?,?,'s',1)", (A.WRIST_TYPE, uuid))
        con.execute("INSERT INTO healthkit_raw_samples VALUES (?,?,'s',0,?)",
                    (A.WRIST_TYPE, uuid, json.dumps({"end": end, "value": value})))
    got = A.wrist_temperatures(con)
    assert list(got) == [D] and abs(got[D] - 35.2) < 1e-9


def test_audit_prints_aggregates_only(tmp_path):
    r = rows()
    sick(r, D)
    path = tmp_path / "a.sqlite3"
    make_db(path, r)
    con = sqlite3.connect(path)
    con.execute("CREATE TABLE derived_daily_load(date_local TEXT, trimp REAL)")
    con.commit()
    out = fueling_alerts_audit.audit(con, D, 60, None)
    assert out["alerts"]["alert_days"] == 1 and out["alerts"]["episodes"] == 1
    assert out["fueling"]["rides_730d"] == 0
    assert D.isoformat() not in json.dumps(out)


def resting(value, sessions_days=(), spread=False):
    """The resting-HR metric of day D. Stable baseline: 52-54 bpm; spread: median 53, robust sd about 5.9."""
    r = rows()
    if spread:
        for i in range(1, 29):
            r[D - timedelta(days=i)]["resting_hr"] = 49 + (i % 3) * 4
    for i in sessions_days:
        r[D - timedelta(days=i)]["sessions"] = 1
    r[D]["resting_hr"] = value
    return next(m for m in A.assess_day(D, r, {})["metrics"] if m["name"] == "resting_hr")


@pytest.mark.parametrize("trained", [(0,), (1,), (0, 1)])
def test_training_days_need_both_a_large_rise_and_an_unusual_one(trained):
    assert not resting(62, trained)["flagged"]                       # +9 on a stable baseline, z = 3
    got = resting(63, trained)                                       # +10 and z = 3
    assert got["rule"] == "training" and got["flagged"] and not got["marked"]
    assert resting(66, trained)["marked"]                            # +13
    got = resting(66, trained, spread=True)                          # +13 but ordinary for a noisy baseline
    assert got["z"] < 3 and not got["flagged"] and not got["marked"]


def test_a_stable_baseline_small_rise_does_not_flag_on_a_training_day():
    got = resting(58, (0,))
    assert got["delta"] == 5 and got["z"] == 3.0 and not got["flagged"]
    got = resting(58)                                                # the same figure on a rest day
    assert got["rule"] == "rest" and got["flagged"]
    assert resting(58, (2,))["rule"] == "rest"                       # two days ago does not count


def test_rest_days_still_need_only_one_of_the_two():
    assert resting(58, spread=True)["flagged"]                       # +5 although z is small
    got = resting(56)                                                # +3 but z >= 2 on a stable baseline
    assert got["delta"] < 5 and got["z"] >= 2 and got["flagged"]

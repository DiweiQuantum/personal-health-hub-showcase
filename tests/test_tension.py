import json
import math
from datetime import datetime, timedelta
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.hubanalytics import bedtime, energy, energy_model, tension
from app.hubanalytics import weekly_review
from test_energy import DAY, DAY_STR, HI, LO, baseline, health, make_db, raw, tension_history, workout

BASE = {"resting_hr": 60.0, "ln_sdnn": math.log(50), "ln_sdnn_sd": .1, "resting_n": 14, "hrv_n": 14}
S = 900


@pytest.fixture(autouse=True)
def quarter_hour_slots(monkeypatch):
    """These cases are written in 15-minute slots; the 5-minute default is covered in test_slots_5min.py."""
    monkeypatch.setattr(energy.tension_model, "SLOT_S", 900)


def run(**kw):
    args = dict(heart=[], hrv=[], steps=[], energy=[], sleep=[], workouts=[], base=BASE, now=None)
    args.update(kw)
    return tension.compute(LO, HI, **args)


def beats(slot, bpm):
    return [(LO + slot * S + n, bpm) for n in (10, 400, 700)]


def test_quiet_slots_are_scored_and_everything_else_is_not():
    got = run(heart=beats(40, 80) + beats(41, 80) + beats(42, 80) + beats(44, 150) + beats(46, 90) + beats(4, 55),
              steps=[(LO + 41 * S + 5, 61, "watch")], energy=[(LO + 42 * S + 5, 16, "watch")],
              workouts=[(LO + 44 * S, LO + 45 * S)], sleep=[(LO, LO + 10 * S)])
    states = {i: got["series"][i]["state"] for i in (4, 40, 41, 42, 44, 45, 46, 47, 52, 53)}
    assert states == {4: "sleep", 40: "quiet", 41: "active", 42: "active", 44: "exercise", 45: "recovery",
                      46: "recovery", 47: "recovery", 52: "recovery", 53: "no_data"}
    assert got["series"][40]["score"] == 50.0 and got["series"][44]["score"] is None
    assert got["other_minutes"]["exercise"] == 15 and got["other_minutes"]["recovery"] == 120
    assert sum(got["band_minutes"].values()) == 15


def test_limits_are_inclusive_and_sources_are_not_added_together():
    both = [(LO + 40 * S + 5, 60, "watch"), (LO + 40 * S + 9, 60, "phone")]
    assert run(heart=beats(40, 70), steps=both)["series"][40]["state"] == "quiet"
    assert run(heart=beats(40, 70), steps=both + [(LO + 40 * S + 20, 1, "watch")])["series"][40]["state"] == "active"


@pytest.mark.parametrize("score,key", [(0, "relaxed"), (25, "relaxed"), (25.4, "relaxed"), (26, "light"), (50, "light"),
                                       (51, "moderate"), (75, "moderate"), (76, "high"), (100, "high")])
def test_band_edges(score, key):
    assert tension.band(score)[0] == key


def test_score_and_hrv_correction():
    assert tension.score_slot(65, BASE, [])[0] == 0 and tension.score_slot(95, BASE, [])[0] == 100
    plain = tension.score_slot(80, BASE, [])[0]
    low = tension.score_slot(80, BASE, [50 * math.exp(-.2)])           # HRV two sd below usual
    high = tension.score_slot(80, BASE, [50 * math.exp(.2)])
    assert plain == 50 and low[0] == pytest.approx(62) and high[0] == pytest.approx(38) and low[1] == pytest.approx(-2)
    assert tension.score_slot(80, BASE, [1])[0] == pytest.approx(68)    # z clipped at 3
    got = run(heart=beats(40, 80), hrv=[(LO + 38 * S, 50 * math.exp(-.2))])
    assert got["series"][40]["score"] == 62.0
    assert run(heart=beats(40, 80), hrv=[(LO + 30 * S, 20.0)])["series"][40]["score"] == 50.0     # too far away


def test_current_staleness_and_degraded_inputs():
    got = run(heart=beats(40, 80), now=LO + 40 * S + 800)
    assert got["current"]["label"] == "轻度" and not got["current"]["stale"] and len(got["series"]) == 41
    assert tension.refresh_staleness(got, LO + 40 * S + 700 + 181 * 60)["current"]["stale"]
    none = run(heart=beats(40, 80), base={"resting_hr": None})
    assert none["status"] == "insufficient_baseline" and none["current"] is None
    assert run()["status"] == "no_quiet_data"


def test_baselines_need_enough_apple_days():
    con = make_db()
    tension_history(con, 60, 6)
    assert tension.baselines(con, DAY)["resting_hr"] is None
    tension_history_more = make_db()
    tension_history(tension_history_more, 58, 7)
    assert tension.baselines(tension_history_more, DAY)["resting_hr"] == 58


def tense_db():
    con = make_db()
    health(con, offset=420)
    baseline(con)
    tension_history(con)
    for i in range(56, 68):                                            # 14:00-17:00 sitting, heart rate 82
        for n in (10, 500):
            raw(con, energy.HK_HR, f"t{i}{n}", start=LO + i * S + n, value=82)
    for i in range(30, 56):
        raw(con, energy.HK_HR, f"c{i}", start=LO + i * S + 10, value=62)
    workout(con, energy._iso(LO + 18 * 3600), 3600, 40)
    return con


def test_energy_breakdown_matches_the_curve_and_explains_the_drain(monkeypatch):
    monkeypatch.delenv("PERSONAL_HEALTH_HUB_TENSION_NAME", raising=False)
    con = tense_db()
    payload = energy.build_day(con, DAY)
    b = payload["breakdown"]
    assert b["tension"] < 0 and b["exercise"] < 0 and b["rest"] > 0
    change = payload["current_value"] - payload["initial_value"]
    assert sum(b.values()) == pytest.approx(change, abs=.05)
    assert payload["drain_note"].startswith("14:00–17:00 持续中度压力，额外消耗 ")
    assert -b["tension"] == pytest.approx(payload["depletion"]["stress"])
    monkeypatch.setenv("PERSONAL_HEALTH_HUB_TENSION_NAME", "负担值")
    assert "负担值" in energy.build_day(con, DAY)["drain_note"]


def test_tension_endpoint_reads_what_energy_stored():
    con = tense_db()
    app = FastAPI()
    energy.register_energy_routes(app, con, [])
    client = TestClient(app)
    assert client.get(f"/api/analytics/tension?date={DAY_STR}").json()["status"] == "not_computed"
    energy.recompute_energy(con, DAY, DAY)
    got = client.get(f"/api/analytics/tension?date={DAY_STR}").json()
    assert got["status"] == "ok" and got["name"] == "压力" and "不等于心理压力" in got["note"]
    assert got["band_minutes"]["moderate"] == 180 and got["current"]["stale"]
    assert client.get("/api/analytics/tension?date=2026-13-01").status_code == 422


def bed_db(trimp_today=0.0):
    con = tense_db()
    energy.recompute_energy(con, DAY, DAY)
    con.execute("CREATE TABLE calendar_events(event_type TEXT, start_time_utc TEXT)")
    con.execute("CREATE TABLE IF NOT EXISTS athlete_settings_history(id INTEGER PRIMARY KEY, setting_name TEXT, value_json TEXT, effective_from TEXT)")
    con.execute("UPDATE derived_daily_health SET sleep_s=28800, sleep_offset_min=420")
    for i in range(1, 29):
        con.execute("INSERT INTO derived_daily_load(date_local,sessions,sessions_with_load,trimp,ctl,atl,tsb,algorithm_version,params_hash,computed_at)"
                    " VALUES (?,1,1,?,0,0,0,'t','t','t')", ((DAY - timedelta(days=i)).isoformat(), 40 + i))
    con.execute("INSERT INTO derived_daily_load(date_local,sessions,sessions_with_load,trimp,ctl,atl,tsb,algorithm_version,params_hash,computed_at)"
                " VALUES (?,1,1,?,0,0,0,'t','t','t')", (DAY_STR, trimp_today))
    return con


def test_sleep_target_grows_with_a_heavy_or_tense_day():
    rules = lambda c, d: ({}, {}, {"status": "planned", "decision": "train"})
    tense = bedtime.suggest(bed_db(10), DAY, rules)
    assert (tense["extra_min"], tense["target_sleep_h"], tense["should_push"]) == (30, 8.5, False)
    assert "今天压力偏高的时间长" in tense["why"] and "多留 30 分钟" in tense["why"] and tense["tip"] is None
    both = bedtime.suggest(bed_db(200), DAY, rules)
    assert (both["extra_min"], both["target_sleep_h"]) == (60, 9.0) and "今天训练量大" in both["why"]
    assert both["bedtime"] == "21:45"                                   # 07:00 - 9 h - 15 min
    assert "目标睡 9.0 小时" in bedtime.message(both)


def test_evening_tension_adds_a_tip():
    con = bed_db(10)
    row = con.execute("SELECT payload_json FROM derived_daily_energy").fetchone()[0]
    payload = json.loads(row)
    payload["tension"]["series"][76] = {"time": energy._iso(LO + 19 * 3600), "state": "quiet", "score": 70.0, "band": "moderate"}
    con.execute("UPDATE derived_daily_energy SET payload_json=?", (json.dumps(payload),))
    got = bedtime.suggest(con, DAY, lambda c, d: ({}, {}, {"status": "planned", "decision": "train"}))
    assert got["tip"] == bedtime.TIP and bedtime.TIP in bedtime.message(got)


def test_weekly_review_summarises_tension():
    con = tense_db()
    energy.recompute_energy(con, DAY, DAY)
    got = weekly_review._tension(con, DAY - timedelta(days=6), DAY)
    assert got["days"] == 1 and got["mean_minutes"]["moderate"] == 180 and got["tense_days"] == 1
    assert weekly_review._tension(make_db(), DAY - timedelta(days=6), DAY) is None


def test_the_old_name_is_gone_from_everything_a_user_reads():
    """The reading is called 压力; only the note explaining what it measures still says 身体紧绷状态."""
    app_dir = Path(tension.__file__).resolve().parents[1]
    found = [f"{p.name}: {line.strip()}" for p in app_dir.rglob("*") if p.suffix in {".py", ".js", ".html", ".css"}
             for line in p.read_text(encoding="utf-8").splitlines() if "紧绷" in line.replace("身体紧绷状态", "")]
    assert found == []


def test_recovery_lasts_longer_after_an_unusually_hard_workout():
    day = 86400
    history = [(LO - (20 - i) * day, LO - (20 - i) * day + 3600, 40.0 + i) for i in range(12)]
    hard, easy = (LO + 3600, LO + 7200, 180.0), (LO + 40000, LO + 43600, 45.0)
    assert tension.recovery_windows(history + [hard, easy], LO, HI) == [(LO + 7200, LO + 7200 + 180 * 60), (LO + 43600, LO + 43600 + 120 * 60)]
    assert tension.recovery_windows([hard], LO, HI) == [(LO + 7200, LO + 7200 + 120 * 60)]      # too little history
    assert tension.recovery_windows([(LO - 7200, LO - 1800, None)], LO, HI) == [(LO - 1800, LO + 5400)]
    assert tension.recovery_windows([(LO - 90000, LO - 86400, 50.0)], LO, HI) == []


def test_heart_rate_after_a_workout_costs_nothing_extra():
    con = tense_db()                                                    # workout 18:00-19:00
    before = energy.build_day(con, DAY)
    for i in range(76, 84):                                             # 19:00-21:00 still at 95
        raw(con, energy.HK_HR, f"after{i}", start=LO + i * S + 10, value=95)
    after = energy.build_day(con, DAY)
    assert [after["tension"]["series"][i]["state"] for i in range(76, 84)] == ["recovery"] * 8
    assert after["depletion"]["stress"] == before["depletion"]["stress"] and after["recharge"] == before["recharge"]
    # the only further cost is the workout's own recovery tail, which the new observations let the curve show
    load = after["events"][0]["load"]
    assert 0 < after["depletion"]["exercise"] - before["depletion"]["exercise"] <= energy_model.MODEL["epoc_tail_per_load"] * load


def test_last_evenings_workout_still_counts_as_recovery():
    con = make_db()
    health(con)
    tension_history(con)
    workout(con, energy._iso(LO - 3600), 3000, 40)                      # ended 10 minutes before midnight
    raw(con, energy.HK_HR, "night", start=LO + 600, value=90)
    assert energy.build_day(con, DAY)["tension"]["series"][0]["state"] == "recovery"

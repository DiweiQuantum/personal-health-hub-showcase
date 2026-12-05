"""Energy model v2: intensity x time, cumulative exercise load and its tail, configuration, calibration. Synthetic."""
import math
from datetime import timedelta

import pytest

from app.cli import calibrate_energy
from app.hubanalytics import energy, energy_model as M
from test_energy import DAY, LO, baseline, health, make_db, raw, tension_history, workout

S = 900


@pytest.fixture(autouse=True)
def quarter_hour_slots(monkeypatch):
    """These cases are written in 15-minute slots; the 5-minute default is covered in test_slots_5min.py."""
    monkeypatch.setattr(energy.tension_model, "SLOT_S", 900)


def test_intensities_have_the_configured_edges():
    assert M.stress_intensity(12, None) == 0 and M.stress_intensity(35, None) == 1 and M.stress_intensity(80, None) == 1
    assert M.stress_intensity(23.5, None) == .5 and M.recovery_intensity(6, None) == .5
    assert M.recovery_intensity(12, None) == 0 and M.recovery_intensity(0, None) == 1 == M.recovery_intensity(-20, None)
    assert M.stress_intensity(23.5, -2) == .75 and M.stress_intensity(23.5, 2) == .5          # low HRV adds, high does not
    assert M.recovery_intensity(6, 2) == .75 and M.recovery_intensity(6, -2) == .5
    assert M.stress_intensity(12, -3) == 0                                                    # HRV alone is not stress


def test_loads_are_intensity_times_duration():
    assert M.quiet_loads(35, None, 3600) == (6.0, 0.0) and M.quiet_loads(0, None, 3600) == (0.0, 1.2)
    assert M.quiet_loads(23.5, None, S) == (pytest.approx(.75), 0.0)
    assert M.quiet_loads(35, None, 2 * S)[0] == pytest.approx(2 * M.quiet_loads(35, None, S)[0])


def test_sleep_charge_follows_duration_quality_and_heart_rate():
    low = [(LO + i * 300, 55.0) for i in range(96)]
    high = [(t, 90.0) for t, _ in low]
    assert M.sleep_charge(LO, LO + 8 * 3600, low, 60, 1.0) == pytest.approx(16)
    assert M.sleep_charge(LO, LO + 8 * 3600, high, 60, 1.0) == pytest.approx(8)              # floor intensity
    assert M.sleep_charge(LO, LO + 8 * 3600, [(t, 70.0) for t, _ in low], 60, 1.0) == pytest.approx(8)
    assert M.sleep_charge(LO, LO + 3600, [], 60, None) == pytest.approx(1.0)                  # quality floor, no heart rate
    assert M.sleep_charge(LO, LO + 3600, high, None, 1.0) == pytest.approx(2.0)               # no baseline: not judged


def steady(start, minutes, bpm, every=60):
    return [(start + i * every, bpm) for i in range(int(minutes * 60 / every))]


def test_fatigue_only_rises_while_exercising_then_falls_exponentially():
    item = M.fatigue(0, 3600, steady(0, 60, 150), 60, 180, 999)
    assert item.basis == "heart_rate" and item.total == pytest.approx(60 * M.load_rate(.75))
    path = [M.fatigue_at(item, t) for t in range(0, 3601, 60)]
    assert path[0] == 0 and all(b >= a for a, b in zip(path, path[1:])) and path[-1] == pytest.approx(item.total)
    tau = M.MODEL["epoc_tau_min"] * 60
    assert M.fatigue_at(item, 3600 + tau) == pytest.approx(item.total / math.e)
    assert M.load_rate(.9) - M.load_rate(.7) > M.load_rate(.5) - M.load_rate(.3)              # steeper when harder


def test_exercise_cost_adds_up_over_any_split_and_ends_at_the_configured_total():
    item = M.fatigue(0, 3600, steady(0, 60, 150), 60, 180, None)
    cuts = [0, 700, 1800, 3600, 4000, 9000, 500000]
    parts = [M.exercise_cost(item, a, b) for a, b in zip(cuts, cuts[1:])]
    assert all(p >= 0 for p in parts)
    whole = (M.MODEL["epoc_cost_per_load"] + M.MODEL["epoc_tail_per_load"]) * item.total
    assert sum(parts) == pytest.approx(M.exercise_cost(item, 0, 500000)) == pytest.approx(whole)


def test_poor_heart_rate_falls_back_to_the_session_load():
    for heart, rest, peak in (([], 60, 180), (steady(0, 10, 150), 60, 180), (steady(0, 60, 150), None, 180), (steady(0, 60, 150), 60, None)):
        item = M.fatigue(0, 3600, heart, rest, peak, 80)
        assert (item.basis, item.total) == ("session_load", 80)
        assert M.fatigue(0, 3600, heart, rest, peak, None) is None
    partly = M.fatigue(0, 3600, steady(0, 45, 150), 60, 180, 80)                              # 45 of 60 min and a 5 min hold
    assert partly.basis == "heart_rate" and partly.total == pytest.approx(60 * M.load_rate(.75))


def test_configuration_can_be_overridden_and_is_restored():
    before = dict(M.MODEL)
    with M.overridden(c2_stress_per_hour=12.0):
        assert M.quiet_loads(35, None, 3600)[0] == 12
    assert M.MODEL == before
    with pytest.raises(KeyError):
        with M.overridden(nonsense=1):
            pass
    assert 0 < M.MODEL["sleep_intensity_floor"] <= 1 and M.MODEL["relax_delta_full"] < M.MODEL["relax_delta_zero"]
    assert M.MODEL["relax_delta_zero"] <= M.MODEL["stress_delta_zero"] < M.MODEL["stress_delta_full"]     # never both at once


def day_db():
    con = make_db()
    health(con, offset=420)
    baseline(con)
    tension_history(con)
    con.execute("INSERT INTO derived_runs (job,computed_at,params_json,summary_json) VALUES ('hubanalytics','t',?,'{}')",
                ('{"load": {"hr_rest": 60, "hr_max": 180}}',))
    raw(con, energy.HK_SLEEP, "night", start=LO, end=LO + 7 * 3600, categoryValue=3)
    for i in range(7 * 4, 22 * 4):
        bpm = 150 if 72 <= i < 76 else 85 if 56 <= i < 68 else 62
        for n in range(15 if 72 <= i < 76 else 2):
            raw(con, energy.HK_HR, f"h{i}-{n}", start=LO + i * S + n * (60 if 72 <= i < 76 else 400) + 5, value=bpm)
    workout(con, energy._iso(LO + 72 * S), 3600, 55)
    return con


def test_the_day_adds_up_and_exercise_uses_heart_rate():
    payload = energy.build_day(day_db(), DAY)
    assert payload["algorithm_version"] == "custom-energy-v5" and payload["model"] == M.NAME
    assert payload["evidence_level"] == "custom_unvalidated"
    change = payload["current_value"] - payload["initial_value"]
    assert sum(payload["breakdown"].values()) == pytest.approx(change, abs=.05)
    event = payload["events"][0]
    assert event["load_basis"] == "heart_rate" and event["load"] == pytest.approx(60 * M.load_rate(.75), rel=.02)
    assert -event["delta"] == pytest.approx(payload["depletion"]["exercise"], abs=.01)
    series = payload["tension"]["series"]
    expected = sum(M.quiet_loads(s["delta"], s["hrv_z"], S)[0] for s in series if s["state"] == "quiet" and s["delta"] is not None)
    assert payload["depletion"]["stress"] == pytest.approx(expected, abs=.05)
    assert [series[i]["state"] for i in range(76, 84)] == ["recovery"] * 8                     # recovery is never stress
    values = {energy._epoch(s["time"]): s["value"] for s in payload["series"]}
    assert values[LO + 75 * S] < values[LO + 71 * S] and values[LO + 83 * S] <= values[LO + 76 * S]


def test_last_evenings_workout_still_pays_its_tail_today():
    con = make_db()
    health(con)
    tension_history(con)
    workout(con, energy._iso(LO - 7200), 3600, 100)                       # yesterday 22:00-23:00
    raw(con, energy.HK_HR, "morning", start=LO + 6 * 3600, value=60)
    payload = energy.build_day(con, DAY)
    tau = M.MODEL["epoc_tau_min"] / 60
    left = M.MODEL["epoc_tail_per_load"] * 100 * (math.exp(-1 / tau) - math.exp(-8 / tau))
    assert payload["depletion"]["exercise"] == pytest.approx(left, abs=.05)


def test_calibration_needs_three_weeks_of_check_ins():
    con = day_db()
    con.execute("CREATE TABLE subjective_checkin(date_local TEXT PRIMARY KEY, feel INTEGER, note TEXT)")
    assert "不足以校准" in calibrate_energy.report(calibrate_energy.calibrate(con))
    for i in range(25):
        con.execute("INSERT INTO subjective_checkin VALUES (?,?,NULL)", ((DAY + timedelta(days=i + 1)).isoformat(), 1 + i % 5))
    got = calibrate_energy.calibrate(con)
    assert got["status"] == "insufficient" and got["checkins"] == 25 and got["pairs"] == 1    # check-ins without energy days
    assert "不足以校准" in calibrate_energy.report(got)


def test_calibration_suggests_but_changes_nothing():
    con = make_db()
    con.execute("CREATE TABLE subjective_checkin(date_local TEXT PRIMARY KEY, feel INTEGER, note TEXT)")
    tension_history(con, days=60)
    for i in range(24):
        day = DAY - timedelta(days=24 - i)
        start, _ = energy._span(day, energy.DEFAULT_TZ)
        con.execute("""UPDATE derived_daily_health SET sleep_s=28800, sleep_efficiency=0.9, sleep_offset_min=420
                       WHERE date_local=?""", (day.isoformat(),))
        for n in range(8):                                     # the harder days read higher, and feel worse the next day
            raw(con, energy.HK_HR, f"c{i}-{n}", start=start + 10 * 3600 + n * S + 5, value=62 + (i % 5) * 8)
        con.execute("INSERT INTO subjective_checkin VALUES (?,?,NULL)", ((day + timedelta(days=1)).isoformat(), 5 - i % 5))
    before, changes = dict(M.MODEL), con.total_changes
    got = calibrate_energy.calibrate(con)
    assert got["status"] == "ok" and got["pairs"] == 24 and got["tried"] == 25 and got["best"]["end"] > 0.8
    assert M.MODEL == before and con.total_changes == changes
    assert "仅为建议" in calibrate_energy.report(got)

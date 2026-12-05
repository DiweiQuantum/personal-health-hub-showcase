"""The default 5-minute pressure slots and energy steps. Synthetic."""
import pytest

from app.hubanalytics import energy, tension
from test_energy import DAY, LO, HI, baseline, health, make_db, raw, tension_history

BASE = {"resting_hr": 60.0, "ln_sdnn": None, "ln_sdnn_sd": None}


def compute(**kw):
    args = dict(heart=[], hrv=[], steps=[], energy=[], sleep=[], workouts=[], base=BASE)
    args.update(kw)
    return tension.compute(LO, HI, **args)


def test_defaults_are_five_minutes_and_continuous():
    assert tension.SLOT_S == 300
    heart = [(LO + i * 300 + 10, 62 + i % 30) for i in range(288)]
    got = compute(heart=heart)
    assert len(got["series"]) == 288 and got["slot_minutes"] == 5 and sum(got["band_minutes"].values()) == 1440
    assert len({s["score"] for s in got["series"]}) > 20 and got["peak"] == max(round(s["score"]) for s in got["series"])
    assert 0 <= got["average"] <= got["peak"] <= 100


def test_movement_is_judged_over_the_quarter_hour_around_the_slot():
    heart = [(LO + i * 300 + 10, 80) for i in range(12)]
    got = compute(heart=heart, steps=[(LO + 5 * 300 + 5, 61, "w")])
    states = [s["state"] for s in got["series"][:12]]
    assert states[3:8] == ["quiet", "active", "active", "active", "quiet"]


def test_energy_moves_in_five_minute_steps_on_dense_days_and_still_adds_up():
    con = make_db()
    health(con, offset=420)
    baseline(con)
    tension_history(con)
    for i in range(84, 264):                                          # 07:00-22:00, a reading every five minutes
        raw(con, energy.HK_HR, f"h{i}", start=LO + i * 300 + 7, value=85 if 168 <= i < 200 else 62)
    payload = energy.build_day(con, DAY)
    assert payload["algorithm_version"] == "custom-energy-v5" and payload["step_min"] == 5
    times = [energy._epoch(s["time"]) for s in payload["series"]]
    assert len(times) > 150 and min(b - a for a, b in zip(times, times[1:])) == 300
    assert payload["current_value"] - payload["initial_value"] == pytest.approx(sum(payload["breakdown"].values()), abs=.05)


def test_a_sparse_day_stays_hourly():
    con = make_db()
    health(con)
    raw(con, energy.HK_HR, "one", start=LO + 3600, value=70)
    assert energy.build_day(con, DAY)["step_min"] == 60

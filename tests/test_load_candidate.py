"""PHH load candidate contracts and hand-calculated guards."""
import json
import math
from datetime import date

import pytest

from app.hubanalytics.load import (cycling_load, fit_power_hr_to_tss, gap_aware_normalized_power,
                                    chronological_banister, replay_365d, trimp_coefficient)
from app.db import Database
from app.hubanalytics.l2 import build_candidate_daily, ensure_tables, update_session_features


def sample_series(power=200.0, hr=140.0, n=60):
    return [{"timestamp": i, "power_w": power, "hr_bpm": hr} for i in range(n)]


def test_gap_aware_np_does_not_bridge_gap():
    samples = sample_series(n=20) + [{"timestamp": 100 + i, "power_w": 400.0, "hr_bpm": 160.0} for i in range(20)]
    assert gap_aware_normalized_power(samples) is None  # neither contiguous segment reaches 30 s
    continuous = sample_series(power=200, n=40)
    assert gap_aware_normalized_power(continuous) == pytest.approx(200.0)


def test_np_rolls_mean_before_fourth_power_and_weights_irregular_samples():
    samples = [{"t": 0, "watts": 100}, {"t": 10, "watts": 200}, {"t": 20, "watts": 300},
               {"t": 29, "watts": 0}]
    assert gap_aware_normalized_power(samples) == pytest.approx((100*10 + 200*10 + 300*9) / 30)
    varying = [{"t": i, "watts": i * 10} for i in range(31)]
    assert gap_aware_normalized_power(varying) == pytest.approx(((145**4 + 155**4) / 2)**.25)


def test_ftp_as_of_tss_uses_activity_duration_and_explicit_units():
    result = cycling_load(sample_series(n=60), ftp_w=250, elapsed_duration_s=120)
    assert result["np_w"] == pytest.approx(200)
    assert result["active_duration_s"] == 60
    assert result["tss"] == pytest.approx(60 * 200 * .8 / (250 * 3600) * 100)
    assert result["units"]["tss"] == "points"
    assert result["fallback"] == "none"


def test_sex_default_female_and_override():
    assert trimp_coefficient() == 1.92
    assert trimp_coefficient("female") == 1.67
    assert trimp_coefficient("female", 1.8) == 1.8
    assert cycling_load(sample_series(n=40), ftp_w=None, hr_rest=50, hr_max=190, sex="female")["trimp"] > 0


def test_fallback_is_not_mixed_into_tss():
    result = cycling_load([{"timestamp": i, "hr_bpm": 140} for i in range(60)], ftp_w=250,
                          hr_rest=50, hr_max=190)
    assert result["tss"] is None and result["trimp"] is not None
    assert result["fallback"] == "partial_hr_trimp"


def test_tss_and_trimp_use_their_own_observed_durations():
    samples = [{"t": i, "power_w": 200 if i < 30 else None, "hr_bpm": 140 if i % 2 == 0 else None}
               for i in range(60)]
    result = cycling_load(samples, ftp_w=250, hr_rest=50, hr_max=190)
    assert result["tss_duration_s"] == 30 and result["trimp_duration_s"] == 59
    assert result["tss"] == pytest.approx(30 * .8**2 / 36)
    assert cycling_load(sample_series(hr=None), ftp_w=250, hr_rest=50, hr_max=190)["trimp"] is None
    assert cycling_load(sample_series(), ftp_w=None)["fallback"] != "none"


def test_fit_sample_and_stability_gate():
    rows = [{"power_w": p, "hr_bpm": h, "tss": 20 + 2 * p + 3 * h}
            for p, h in ((200 + i, 120 + i % 5) for i in range(40))]
    fit = fit_power_hr_to_tss(rows)
    assert fit["fit_type"] == "ols_power_hr" and fit["n"] == 40 and fit["accepted"]
    assert fit["r2"] > .99 and fit["coefficients"] == pytest.approx({"intercept": 20, "power_w": 2, "hr_bpm": 3})
    assert fit_power_hr_to_tss(rows[:29])["reason"] == "sample_gate"
    singular = [{**r, "hr_bpm": 20 + r["power_w"] / 2} for r in rows]
    assert fit_power_hr_to_tss(singular)["reason"] == "unstable_matrix"


def test_chronological_adapter_and_365d_offline_replay():
    rows = chronological_banister([{"date": "2026-01-03", "load": 30}, {"date": "2026-01-01", "load": 10},
                                    {"date": "2026-01-01", "load": 20}])
    assert [r["date"] for r in rows] == ["2026-01-01", "2026-01-03"]
    assert rows[1]["banister_state"] == pytest.approx(30 * (1 - math.exp(-1/42)) * (1 + math.exp(-2/42)))
    replay = replay_365d([{"date": "2026-11-25", "load": 100}], date(2026, 11, 25))
    assert len(replay["rows"]) == 365 and replay["final"]["date"] == "2026-11-25"


def test_candidate_writer_backfills_and_uses_dated_confirmed_zones_without_changing_legacy(tmp_path):
    db = Database(tmp_path / "candidate.sqlite3")
    db.initialize()
    con = db.connection
    ensure_tables(con)
    d = date(2026, 1, 2)
    sessions = []
    for aid, sport, day in ((1, "Ride", "2026-01-01"), (2, "Ride", d.isoformat()), (3, "Run", d.isoformat()),
                            (4, "Ride", d.isoformat())):
        con.execute("INSERT INTO activities(id,source_system,source_record_id,activity_type,start_time_utc) VALUES (?,?,?,?,?)",
                    (aid, "test", str(aid), sport, f"{day}T10:00:00Z"))
        sessions.append(dict(activity_id=aid, group_id=aid, source_system="test", date_local=day,
                             activity_type=sport, duration_s=60, average_hr_bpm=140))
        for name, values in (("timestamp", list(range(60))), ("heart_rate", [140]*60), ("power", [0]*60)):
            blob = "invalid" if aid == 4 and name == "timestamp" else json.dumps(values)
            con.execute("INSERT INTO activity_streams(activity_id,stream_name,unit,time_basis,values_json) VALUES(?,?,'provider','sample_index',?)",
                        (aid, name, blob))
    con.execute("INSERT INTO athlete_settings_history(setting_name,value_json,effective_from,source_system) VALUES ('ftp_w','250','2026-01-01','user')")
    params = dict(hr_rest=50, hr_max=190, k=1.92)
    update_session_features(con, sessions, params, "before")
    con.execute("DELETE FROM derived_session_load_candidate WHERE activity_id=1")
    con.execute("INSERT INTO athlete_settings_history(setting_name,value_json,effective_from,source_system) VALUES (?,?,?,?)",
                ("heart_zones_cycling", json.dumps(dict(hr_rest=70, hr_max=180, lthr=160)), d.isoformat(), "phh_user"))
    stats = update_session_features(con, sessions, params, "after")
    assert stats["unchanged"] == 4 and stats["stream_parse_errors"] == 1
    rows = con.execute("SELECT parameters_json,trimp_points,tss_points,flags_json,computed_at FROM derived_session_load_candidate ORDER BY activity_id").fetchall()
    assert json.loads(rows[0][0])["hr_rest"] == 50 and rows[0][4] == "after"
    assert json.loads(rows[1][0])["hr_rest"] == 70 and rows[1][4] == "after"
    assert rows[0][1] > rows[1][1] > 0 and rows[1][2] == 0
    assert rows[2][1] > 0 and rows[2][2] is None and rows[2][4] == "before"
    assert rows[3][1] > 0 and "stream_parse_error" in rows[3][3] and "average_hr_fallback" in rows[3][3]
    build_candidate_daily(con, d, "after")
    day = con.execute("SELECT cycling_tss_points,load_by_sport_json,mixed_units_summed FROM derived_daily_load_candidate WHERE date_local=?", (d.isoformat(),)).fetchone()
    sports = json.loads(day[1])
    assert day[0] == 0 and day[2] == 0 and sports["run"]["trimp_points"] > 0 and sports["run"]["tss_points"] is None
    db.close()


def test_candidate_uses_power_and_hr_on_separate_axes(tmp_path):
    db = Database(tmp_path / 'split-axes.sqlite3')
    db.initialize()
    c = db.connection
    ensure_tables(c)
    c.execute("INSERT INTO activities(id,source_system,source_record_id,activity_type,start_time_utc) VALUES (1,'test','ride','Ride','2026-01-01T10:00:00Z')")
    c.execute("INSERT INTO athlete_settings_history(setting_name,value_json,effective_from,source_system) VALUES ('ftp_w','250','2026-01-01','user')")
    for name, basis, vals in [('timestamp','sample_index',list(range(60))), ('power','sample_index',[200]*60),
                              ('time','provider_time_stream',list(range(0, 60, 2))), ('heart_rate','provider_time_stream',[160]*30)]:
        c.execute("INSERT INTO activity_streams(activity_id,stream_name,unit,time_basis,values_json) VALUES(1,?,'provider',?,?)",
                  (name,basis,json.dumps(vals)))
    ride = dict(activity_id=1,group_id=1,source_system='test',date_local='2026-01-01',activity_type='Ride',duration_s=60,average_hr_bpm=130)
    update_session_features(c,[ride],dict(hr_rest=50,hr_max=190,k=1.92),'synthetic')
    tss, samples, flags = c.execute('SELECT tss_points,trimp_samples,flags_json FROM derived_session_load_candidate').fetchone()
    assert tss > 0 and samples == 30 and 'average_hr_fallback' not in flags
    db.close()

"""Scores, alerts and pressure prefer our own HRV when its own baseline is there, and never mix the two. Synthetic."""
import json
import math
from datetime import date, timedelta

import pytest

from app.hubanalytics import alerts, energy, hrv_beats, scores
from test_energy import DAY, LO, baseline, health, make_db, raw, tension_history

APPLE = '{"hrv_sdnn_ms": "healthkit:com.apple.health.x", "resting_hr": "healthkit:com.apple.health.x"}'


def rows(own_days, today_own=math.log(40), history_own=math.log(60), apple=55.0):
    out = {}
    for i in range(40):
        d = DAY - timedelta(days=i)
        out[d] = {"hrv_sdnn_ms": apple + (i % 3), "resting_hr": 55 + i % 3, "sources_json": APPLE}
        if i < own_days:
            out[d]["own_ln_rmssd"] = (today_own if i < 7 else history_own) + (i % 3) * .01
    return out


def hrv(result):
    return next(c for c in result["components"] if c["name"] == "hrv")


def test_recovery_uses_our_nights_only_with_their_own_long_enough_baseline():
    got = hrv(scores.recovery(DAY, rows(40), [], v2=True))
    assert got["source"] == "heartbeat_rmssd" and got["value"] == pytest.approx(40, abs=1) and got["baseline"] == pytest.approx(60, abs=1)
    assert got["z"] == -3 and got["baseline_count"] == 28
    short = hrv(scores.recovery(DAY, rows(20), [], v2=True))                 # only 13 baseline nights: Apple, against Apple
    assert short["source"] == "apple_sdnn" and 50 < short["value"] < 60 and 50 < short["baseline"] < 60
    assert hrv(scores.recovery(DAY, rows(0), [], v2=True))["source"] == "apple_sdnn"
    only_us = rows(40)
    for r in only_us.values():
        r["hrv_sdnn_ms"] = None
    assert hrv(scores.recovery(DAY, only_us, [], v2=True))["source"] == "heartbeat_rmssd"
    yesterday = rows(40)
    del yesterday[DAY]["own_ln_rmssd"]
    assert hrv(scores.recovery(DAY, yesterday, [], v2=True))["from_previous_day"] is True


def test_alerts_compare_like_with_like():
    ours = alerts.assess_day(DAY, rows(40, today_own=math.log(30)), {})
    m = next(m for m in ours["metrics"] if m["name"] == "hrv")
    assert m["source"] == "heartbeat_rmssd" and m["flagged"] and m["baseline"] == pytest.approx(60, abs=1)
    assert any("夜间 HRV（RMSSD）" in r for r in ours["reasons"])
    apple = next(m for m in alerts.assess_day(DAY, rows(10), {})["metrics"] if m["name"] == "hrv")
    assert apple["source"] == "apple_sdnn" and not apple["flagged"]


def pressure_db(quiet_days):
    con = make_db()
    health(con, offset=420)
    baseline(con)
    tension_history(con)
    hrv_beats.ensure_tables(con)
    for i in range(1, quiet_days + 1):
        con.execute("INSERT INTO derived_hrv_beats_daily VALUES (?,0,NULL,NULL,NULL,3,?,3,0,'t','t')",
                    ((DAY - timedelta(days=i)).isoformat(), math.log(50) + (i % 3) * .02))
    at = LO + 10 * 3600
    con.execute("INSERT INTO derived_heartbeat_series VALUES ('s',?,?,'awake_quiet',60,0,1,30,?,40,80,'t')", (DAY.isoformat(), at, math.log(30)))
    for n in range(12):
        raw(con, energy.HK_HR, f"h{n}", start=at + n * 300 + 5, value=75)
    return con


def test_pressure_prefers_the_awake_quiet_series_with_their_own_baseline():
    with_ours = energy.build_day(pressure_db(10), DAY)["tension"]
    without = energy.build_day(pressure_db(3), DAY)["tension"]
    assert with_ours["baseline"]["hrv_source"] == "heartbeat_rmssd" and without["baseline"]["hrv_source"] == "apple_sdnn"
    score = lambda t: [s["score"] for s in t["series"] if s["state"] == "quiet"][0]
    assert score(with_ours) > score(without)                                   # RMSSD far below usual raises it

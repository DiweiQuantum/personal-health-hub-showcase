"""Heartbeat series -> RR -> RMSSD / SDNN, cleaning, grouping, upload-triggered refresh, agreement. Synthetic."""
import json
import math
import sqlite3
import uuid
from datetime import date, datetime, timedelta
from statistics import stdev
from zoneinfo import ZoneInfo

import pytest

from app.hubanalytics import health_refresh, hrv_beats as H
from test_energy import make_db, raw

ZONE = ZoneInfo("Asia/Hong_Kong")
DAY = date(2026, 11, 20)


def at(day, hour):
    return datetime(day.year, day.month, day.day, tzinfo=ZONE).timestamp() + hour * 3600


def beats(rr_ms, gaps=()):
    t, out = 0.0, [(0.0, False)]
    for i, rr in enumerate(rr_ms, 1):
        t += rr / 1000
        out.append((t, i in gaps))
    return out


def test_rmssd_sdnn_and_mean_rate_on_a_known_sample():
    rr = [800, 810, 790, 805, 795] * 8
    got = H.metrics(beats(rr))
    diffs = [b - a for a, b in zip(rr, rr[1:])]
    assert got["used"] and got["intervals"] == 40 and got["removed_ratio"] == 0
    assert got["rmssd"] == pytest.approx(math.sqrt(sum(d * d for d in diffs) / len(diffs)), abs=.01)
    assert got["sdnn"] == pytest.approx(stdev(rr), abs=.01) and got["mean_hr"] == pytest.approx(75, abs=.01)
    assert got["ln_rmssd"] == pytest.approx(math.log(got["rmssd"]), abs=1e-3)


def test_gaps_range_and_ectopic_intervals_are_removed():
    rr = [800] * 40
    rr[5], rr[15], rr[25] = 250, 1000, 2500                       # too short, +25 %, too long
    accepted, total = H.clean(beats(rr, gaps={30}))
    assert total == 40 and [i for i in range(1, 41) if i not in {j for j, _ in accepted}] == [6, 16, 26, 30]
    got = H.metrics(beats(rr, gaps={30}))
    assert got["removed_ratio"] == .1 and got["used"] and got["rmssd"] == 0          # no pair across a removed interval
    assert H.clean(beats([800] * 10 + [959] * 3))[0][-1][1] == pytest.approx(959)    # 19.9 % is kept
    # a real change of rate is followed after three agreeing intervals
    assert [round(v) for _, v in H.clean(beats([1000] * 10 + [700] * 10))[0]][-7:] == [700] * 7


def test_bad_or_short_series_are_not_used():
    rr = [800, 1100] * 20
    assert not H.metrics(beats(rr))["used"]
    assert not H.metrics(beats([800] * 19))["used"] and H.metrics(beats([800] * 20))["used"]
    many_gaps = H.metrics(beats([800] * 40, gaps=set(range(1, 10))))
    assert many_gaps["removed_ratio"] > .2 and not many_gaps["used"]


def series(con, start, rr, parts=2):
    uid = str(uuid.uuid4())
    points = [{"time": t, "gap": g} for t, g in beats(rr)]
    size = math.ceil(len(points) / parts)
    for p in range(parts):
        raw(con, H.TYPE, uid, part=p, expected=parts, start=start, end=start + 60, pointTimeBasis="secondsSinceSampleStart",
            points=points[p * size:(p + 1) * size])
    raw(con, H.SDNN_TYPE, str(uuid.uuid4()), start=start + 2, value=round(stdev(rr), 3))


def night_db(nights=8):
    con = make_db()
    for n in range(nights):
        day = DAY - timedelta(days=n)
        raw(con, H.SLEEP_TYPE, f"sleep{n}", start=at(day, -1), end=at(day, 7), categoryValue=3)
        for k in range(4):
            wobble = 5 + n + 3 * k
            series(con, at(day, 1 + k), [900 + (wobble if i % 2 else -wobble) + i % 3 for i in range(60)])
    series(con, at(DAY, 12), [750 + (i % 2) * 20 for i in range(60)])
    raw(con, H.STEPS_TYPE, "walk", start=at(DAY, 15), value=400)
    series(con, at(DAY, 15.02), [600 + (i % 2) * 6 for i in range(60)])
    return con


def test_nights_are_grouped_by_wake_day_and_summarised():
    con = night_db()
    got = H.refresh(con, [DAY - timedelta(days=i) for i in range(10)])
    assert got == {"days": 8, "series": 34}
    row = con.execute("SELECT night_series, night_ln_rmssd, quiet_series, series, rejected FROM derived_hrv_beats_daily WHERE date_local=?",
                      (DAY.isoformat(),)).fetchone()
    assert row[0] == 4 and row[2] == 1 and row[3] == 6 and row[4] == 0 and 2 < row[1] < 4
    contexts = dict(con.execute("SELECT context, count(*) FROM derived_heartbeat_series WHERE date_local=? GROUP BY 1", (DAY.isoformat(),)))
    assert contexts == {"asleep": 4, "awake_quiet": 1, "other": 1}
    assert H.refresh(con, [DAY]) == {"days": 1, "series": 6}                      # idempotent
    assert con.execute("SELECT count(*) FROM derived_heartbeat_series").fetchone()[0] == 34


def test_a_night_with_too_few_series_has_no_headline_value():
    con = make_db()
    raw(con, H.SLEEP_TYPE, "s", start=at(DAY, 0), end=at(DAY, 7), categoryValue=3)
    for k in range(2):
        series(con, at(DAY, 1 + k), [900 + i % 5 for i in range(60)])
    H.refresh(con, [DAY])
    assert con.execute("SELECT night_series, night_ln_rmssd FROM derived_hrv_beats_daily").fetchone()[:2] == (2, None)


def test_agreement_with_apple_sdnn_needs_a_week():
    con = night_db()
    H.refresh(con, [DAY - timedelta(days=i) for i in range(10)])
    got = H.agreement(con, now=datetime.fromtimestamp(at(DAY, 20), ZONE))
    assert got["ready"] and got["days_with_series"] == 8 and got["matched_apple"] == got["series"] == 34
    assert got["r_sdnn_apple"] > .999 and got["median_abs_diff_ms"] < .01
    out = H.summary(con, 30, DAY)
    assert out["status"] == "ok" and out["used_by_scores"] is True and len(out["items"]) == 8
    empty = H.summary(make_db(), 30, DAY)
    assert empty["status"] == "no_series" and empty["agreement"]["ready"] is False


def test_an_upload_of_a_series_queues_both_possible_days():
    body = {"typeID": H.TYPE, "start": at(DAY, 23)}
    assert health_refresh.affected_dates(body, DAY + timedelta(days=1)) == {DAY, DAY + timedelta(days=1)}
    assert H.TYPE in health_refresh.HEALTH_TYPES


def test_agreement_nearest_preserves_inclusive_boundary_and_value_ties():
    apple = sorted([(940, 30), (940, 20), (1060, 10), (1060, 15), (2000, 50)])
    assert H._nearest_sdnn(apple, 1000) == 10     # not earliest timestamp or insertion order
    assert H._nearest_sdnn(apple, 939.9) == 20   # duplicate timestamp: lowest SDNN
    assert H._nearest_sdnn(apple, 2060) == 50
    assert H._nearest_sdnn(apple, 2060.001) is None
    assert H._nearest_sdnn([], 1000) is None

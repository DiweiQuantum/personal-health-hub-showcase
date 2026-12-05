import math
import sqlite3
from datetime import date, timedelta

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app import intervals_calendar as C
from app.hubanalytics import training_plan as T
from app.hubanalytics.api_training_plan import register_training_plan_routes

D = date(2026, 3, 30)      # a Monday


class Fake:
    def __init__(self):
        self.events = [{"id": "1", "external_id": "someone-else", "start": "2026-03-31"},
                       {"id": "2", "name": "[PHH-PLAN] typed by hand", "start": "2026-03-31"}]
        self.deleted, self.next = [], 100

    def list_events(self, oldest, newest):
        return [e for e in self.events if e.get("start", oldest) == oldest]

    def create_event(self, event):
        self.next += 1
        self.events.append({**event, "id": str(self.next), "start": event["start_date_local"][:10]})
        return str(self.next)

    def delete_event(self, event_id):
        self.deleted.append(event_id)
        self.events = [e for e in self.events if e["id"] != event_id]


def snapshot(status, decision="train", minutes=None, **inputs):
    return lambda connection, day: ({}, inputs, {"status": status, "decision": decision, "duration_min": minutes,
                                                 "plan": "p", "target_ctl_growth": {"min": 5, "max": 7}})


MAINTAIN = "planned"


def db(longest=180, ctl=40.0):
    con = sqlite3.connect(":memory:", check_same_thread=False)
    con.execute("CREATE TABLE derived_session_features(date_local TEXT, sport TEXT, duration_s REAL, trimp_banister REAL)")
    con.execute("CREATE TABLE derived_daily_load(date_local TEXT, trimp REAL, ctl REAL, tsb REAL DEFAULT 0)")
    con.execute("CREATE TABLE calendar_events(start_time_utc TEXT, end_time_utc TEXT, event_type TEXT)")
    con.execute("CREATE TABLE athlete_settings_history(id INTEGER PRIMARY KEY, setting_name TEXT, value_json TEXT,"
                " effective_from TEXT, effective_to TEXT)")
    con.execute("INSERT INTO athlete_settings_history VALUES (1,'ftp_w','200','2026-01-01',NULL)")
    for week in range(1, 5):                      # rides Tuesday, Wednesday, Saturday; 1 TRIMP per minute
        for offset in (1, 2, 5):
            day = (D + timedelta(days=offset) - timedelta(weeks=week)).isoformat()
            minutes = longest if offset == 5 else 60
            con.execute("INSERT INTO derived_session_features VALUES (?,'ride',?,?)", (day, 60 * minutes, minutes))
    for i in range(1, 36):
        con.execute("INSERT INTO derived_daily_load(date_local,trimp,ctl) VALUES (?,30,?)", ((D - timedelta(days=i)).isoformat(), ctl))
    con.commit()
    return con


def test_target_conversion_matches_the_ctl_filter():
    ctl, weekly = 40.0, T.target_load(40.0, 5)
    for _ in range(7):
        ctl += (weekly / 7 - ctl) * (1 - math.exp(-1 / 42))
    assert ctl == pytest.approx(45.0)


def assert_never_over_target(plan):
    for week in plan["weeks"]:
        total = week["done_trimp"] + week["committed_trimp"] + week["planned_trimp"]
        assert total <= max(week["target_trimp"], week["done_trimp"] + week["committed_trimp"]) + 0.2


def test_weekly_target_spread_with_alternating_intensity():
    got = T.build_plan(db(), D, snapshot(MAINTAIN))
    week = got["weeks"][0]
    assert not week["deload"] and week["capped"] and week["target_trimp"] == pytest.approx(1.15 * 210)
    assert week["formula_trimp"] == pytest.approx(T.target_load(40, 5), abs=0.1)
    assert [(w["date"], w["kind"]) for w in got["workouts"]] == [
        ("2026-03-31", "hard"), ("2026-04-01", "endurance"), ("2026-04-04", "hard")]
    for w in got["workouts"]:
        assert sum(s["minutes"] for s in w["steps"]) == w["minutes"] <= 180
    assert_never_over_target(got)


def test_hard_days_never_adjacent():
    days = [D + timedelta(days=i) for i in range(7)]
    kinds = T.intensities(days, False, D - timedelta(days=1))
    hard = [d for d in days if kinds[d] == "hard"]
    assert hard and hard[0] != D and all((b - a).days > 1 for a, b in zip(hard, hard[1:]))
    assert set(T.intensities(days, True, None).values()) == {"endurance"}


def test_never_more_than_the_target_and_shortfall_is_reported():
    con = db(longest=60)
    got = T.build_plan(con, D, snapshot(MAINTAIN))
    assert all(w["minutes"] <= 60 for w in got["workouts"]) and got["weeks"][0]["shortfall_trimp"] > 0
    con.execute("INSERT INTO derived_daily_load(date_local,trimp,ctl) VALUES (?,5000,40)", (D.isoformat(),))
    done = T.build_plan(con, D + timedelta(days=1), snapshot(MAINTAIN))
    assert done["weeks"][0]["planned_trimp"] == 0 and not [w for w in done["workouts"] if w["date"] < "2026-04-06"]
    assert_never_over_target(done)


def weekly(*totals, tsb=0.0):
    """A hub whose last len(totals) full weeks (oldest first) had these loads; the 8 weeks before had none."""
    con = db()
    con.execute("DELETE FROM derived_daily_load")
    loads = [0] * 24 + list(totals)
    for n, total in enumerate(reversed(loads), 1):
        for i in range(7):
            con.execute("INSERT INTO derived_daily_load VALUES (?,?,40,?)",
                        ((D - timedelta(weeks=n) + timedelta(days=i)).isoformat(), total / 7, tsb))
    return con


def why(con, monday=D, today=D):
    return T.deload_reason(con, monday, today, 5, "aggressive")


def test_three_met_weeks_in_a_row_bring_a_deload():
    assert why(weekly(600, 600, 600)) == "three_build_weeks"
    assert why(weekly(600, 600)) is None
    got = T.build_plan(weekly(600, 600, 600), D, snapshot(MAINTAIN))
    week = got["weeks"][0]
    assert week["deload"] and week["deload_reason"] == "three_build_weeks"
    assert week["target_trimp"] == pytest.approx(0.6 * 600, abs=0.1)
    assert all(w["kind"] == "endurance" for w in got["workouts"] if w["date"] < "2026-04-06")


def test_the_calendar_alone_never_deloads_and_a_missed_week_restarts_the_count():
    fourth = date(2026, 4, 13)
    assert fourth.isocalendar()[1] % 4 == 0
    con = weekly(600, 600)                                  # the two weeks after it have no load
    assert why(con, fourth, fourth) is None
    assert why(weekly(600, 50, 600)) is None
    assert why(weekly(600, 600, 600, 50)) is None
    assert why(weekly(600, 50, 600, 600, 600)) == "three_build_weeks"


def test_the_count_restarts_after_a_deload_week():
    assert why(weekly(600, 600, 600, 360)) is None          # week four was the deload
    assert why(weekly(600, 600, 600, 360, 600, 600)) is None
    assert why(weekly(600, 600, 600, 360, 600, 600, 600)) == "three_build_weeks"


def set_tsb(con, value, first, days):
    for i in range(days):
        day = (first + timedelta(days=i)).isoformat()
        if not con.execute("UPDATE derived_daily_load SET tsb=? WHERE date_local=?", (value, day)).rowcount:
            con.execute("INSERT INTO derived_daily_load VALUES (?,0,40,?)", (day, value))


def test_three_days_below_the_personal_percentile_bring_the_deload_forward():
    con = weekly(600)
    set_tsb(con, -30, D - timedelta(days=3), 3)
    assert why(con) == "tsb"
    short = weekly(600)
    set_tsb(short, -30, D - timedelta(days=2), 2)
    assert why(short) is None
    middle = weekly(600)
    set_tsb(middle, -30, D, 3)
    assert why(middle, D, D + timedelta(days=1)) is None
    assert why(middle, D, D + timedelta(days=2)) == "tsb"


def spread_history(con, scale=1.0):
    """TSB cycling over -50 .. 0 (times scale): the personal 10th percentile sits near -45 * scale."""
    days = [r[0] for r in con.execute("SELECT date_local FROM derived_daily_load ORDER BY date_local")]
    con.executemany("UPDATE derived_daily_load SET tsb=? WHERE date_local=?",
                    [(-scale * 5 * (i % 11), d) for i, d in enumerate(days)])


@pytest.mark.parametrize("scale", [0.2, 1.0, 7.0])
def test_the_threshold_is_personal_and_independent_of_the_load_unit(scale):
    ordinary = weekly(600)
    spread_history(ordinary, scale)
    set_tsb(ordinary, -30 * scale, D - timedelta(days=3), 3)      # often reached before: not unusual
    assert why(ordinary) is None
    unusual = weekly(600)
    spread_history(unusual, scale)
    set_tsb(unusual, -60 * scale, D - timedelta(days=3), 3)
    assert why(unusual) == "tsb"


def test_too_little_tsb_history_never_triggers():
    con = weekly(600)
    con.execute("DELETE FROM derived_daily_load WHERE date_local<?", ((D - timedelta(days=50)).isoformat(),))
    set_tsb(con, -90, D - timedelta(days=3), 3)
    assert why(con) is None


def test_two_tsb_deloads_are_two_normal_weeks_apart():
    con = weekly(600, 50, 50, 50, 50)
    mondays = [D - timedelta(weeks=n) for n in (3, 2, 1, 0)]
    for n, monday in enumerate(mondays):                          # a deeper Monday-Wednesday run every week
        set_tsb(con, -30 - 20 * n, monday, 3)
    got = [why(con, m, m + timedelta(days=2)) for m in mondays]
    assert got == ["tsb", None, None, "tsb"]


def test_a_late_week_run_deloads_the_next_week_only():
    monday_before, monday_after = D - timedelta(weeks=1), D + timedelta(weeks=1)
    con = weekly(600)
    set_tsb(con, -30, D - timedelta(days=3), 3)             # Friday to Sunday
    assert why(con, monday_before, D) is None and why(con, D) == "tsb" and why(con, monday_after, monday_after) is None
    thursday = weekly(600)
    set_tsb(thursday, -30, D + timedelta(days=1), 3)        # Tuesday to Thursday
    sunday = D + timedelta(days=6)
    assert why(thursday, D, sunday) is None and why(thursday, monday_after, sunday) == "tsb"


def test_a_recorded_deload_week_still_applies():
    week = T.build_plan(db(), D, snapshot(MAINTAIN, deload_week=True))["weeks"][0]
    assert week["deload"] and week["deload_reason"] == "recorded"


@pytest.mark.parametrize("status,inputs,reason", [
    ("insufficient_data", {}, "insufficient_data"), ("protected_week", {"race_week": True}, "race_week")])
def test_blocked_states(status, inputs, reason):
    got = T.build_plan(db(), D, snapshot(status, "hold", **inputs))
    assert got["workouts"] == [] and got["reason"] == reason and got["reason_text"]


def test_recorded_illness_rests_but_other_brakes_recover():
    def braked(reason):
        return lambda c, d: ({}, {}, {"status": "brake", "decision": "rest", "plan": "p", "brake_reasons": [reason],
                                      "target_ctl_growth": {"min": 5, "max": 7}})

    got = T.build_plan(db(), D, braked("illness"))
    assert got["workouts"] == [] and got["reason"] == "brake_rest"
    assert T.build_plan(db(), D, braked("sleep_below_6h_2nights"))["workouts"][0]["kind"] == "recovery"


def test_brake_turns_today_into_recovery_and_carries_the_rest_within_target():
    tuesday = D + timedelta(days=1)
    normal = T.build_plan(db(), tuesday, snapshot(MAINTAIN))
    braked = T.build_plan(db(), tuesday, snapshot("brake", "recovery"))
    today = braked["workouts"][0]
    assert (today["date"], today["kind"], today["minutes"]) == (tuesday.isoformat(), "recovery", 30)
    later = lambda plan: sum(w["minutes"] for w in plan["workouts"] if tuesday.isoformat() < w["date"] < "2026-04-06")
    assert later(braked) >= later(normal)
    assert_never_over_target(braked)


def test_warning_alert_from_the_database_gives_recovery():
    from app.coach.training import training_snapshot
    con = db()
    con.execute("CREATE TABLE derived_daily_health(date_local TEXT, resting_hr REAL, hrv_sdnn_ms REAL, sleep_s REAL, sources_json TEXT)")
    con.execute("INSERT INTO derived_daily_health VALUES (?,60,50,28800,?)",
                (D.isoformat(), '{"resting_hr": "healthkit:com.apple.health.x", "hrv_sdnn_ms": "healthkit:com.apple.health.x"}'))
    con.execute("UPDATE derived_daily_load SET tsb=0")
    con.execute("INSERT INTO derived_daily_load VALUES (?,0,40,0)", (D.isoformat(),))
    assert T.build_plan(con, D, training_snapshot)["coach"]["status"] == "planned"      # unknown states do not block
    con.execute("CREATE TABLE derived_alerts(date_local TEXT, status TEXT, flags INTEGER, persistent INTEGER,"
                " marked INTEGER, reasons_json TEXT, metrics_json TEXT, missing_json TEXT, computed_at TEXT)")
    con.execute("INSERT INTO derived_alerts VALUES (?,'warning',3,1,1,'[]','[]','{}','x')", (D.isoformat(),))
    got = T.build_plan(con, D, training_snapshot)
    assert got["coach"]["reasons"] == ["body_alert_warning"] and got["workouts"][0]["kind"] == "recovery"


def test_busy_day_is_left_alone():
    con = db()
    con.execute("INSERT INTO calendar_events(start_time_utc) VALUES ('2026-03-30T20:00:00+00:00')")      # 31st in HKT
    assert "2026-03-31" not in [w["date"] for w in T.build_plan(con, D, snapshot(MAINTAIN))["workouts"]]


def first_draft(con):
    return T.save_drafts(con, D, snapshot(MAINTAIN))["drafts"]


def test_draft_confirm_push_once_and_withdraw_only_ours():
    con, fake = db(), Fake()
    draft = first_draft(con)[0]
    assert draft["status"] == "draft" and len(fake.events) == 2               # generating writes nothing outside
    day = draft["date"]
    with pytest.raises(ValueError, match="draft_changed"):
        T.push_plan(con, fake, day, "0" * 16, D)
    with pytest.raises(ValueError, match="past_day"):
        T.push_plan(con, fake, day, draft["content_hash"], D + timedelta(days=5))
    first = T.push_plan(con, fake, day, draft["content_hash"], D)
    again = T.push_plan(con, fake, day, draft["content_hash"], D)
    assert first["created"] and not again["created"] and len(fake.events) == 3
    assert fake.events[-1]["external_id"] == f"phh-plan-{day}" and "91-100%" in fake.events[-1]["description"]
    # regenerating never overwrites a pushed day
    regenerated = T.save_drafts(con, D, snapshot(MAINTAIN))
    assert regenerated["drafts"][0]["status"] == "pushed"
    assert_never_over_target(regenerated)
    gone = T.withdraw(con, fake, day)
    assert gone["removed"] == 1 and fake.deleted == [first["remote_id"]] and [e["id"] for e in fake.events] == ["1", "2"]


def test_existing_remote_event_is_not_duplicated():
    con, fake = db(), Fake()
    draft = first_draft(con)[0]
    fake.events.append({"id": "9", "external_id": f"phh-plan-{draft['date']}", "start": draft["date"]})
    got = T.push_plan(con, fake, draft["date"], draft["content_hash"], D)
    assert not got["created"] and got["remote_id"] == "9" and len(fake.events) == 3


def test_new_brake_blocks_an_old_draft(monkeypatch):
    con, fake = db(), Fake()
    draft = first_draft(con)[0]
    monkeypatch.setattr(T, "training_snapshot_status", lambda connection, today: "brake")
    with pytest.raises(ValueError, match="brake_active"):
        T.push_plan(con, fake, draft["date"], draft["content_hash"], D)
    assert len(fake.events) == 2


def test_push_is_off_by_default_and_routes(monkeypatch):
    monkeypatch.delenv(C.FLAG, raising=False)
    assert C.calendar_from_environment() is None
    app = FastAPI()
    register_training_plan_routes(app, db(), [])
    client = TestClient(app)
    assert client.get("/api/training-plan").json() == {"drafts": [], "summary": None}
    assert client.post("/api/training-plan/push", json={"date": "2026-03-31", "content_hash": "0" * 16}).status_code == 503
    app = FastAPI()
    register_training_plan_routes(app, db(), [], lambda: Fake())
    assert TestClient(app).post("/api/training-plan/withdraw", json={"date": "2026-03-31"}).status_code == 409


def test_calendar_adapter_requests():
    seen = []

    class Response:
        status_code, content = 200, b"x"

        def json(self):
            return {"id": 7}

    class Base:
        base_url, headers, timeout = "https://example.test", {}, 1

    cal = C.IntervalsCalendar(Base(), transport=lambda method, url, **kw: seen.append((method, url)) or Response())
    assert cal.create_event({"a": 1}) == "7"
    cal.delete_event("7")
    assert seen == [("POST", "https://example.test/api/v1/athlete/0/events"),
                    ("DELETE", "https://example.test/api/v1/athlete/0/events/7")]
    with pytest.raises(C.IntervalsError):
        cal.delete_event("7/../1")


@pytest.mark.parametrize("mode,factor", [("conservative", 1.05), ("standard", 1.1), ("aggressive", 1.15)])
def test_cap_per_mode_and_formula_wins_when_smaller(mode, factor):
    week = T.week_target(db(), D, 5, 40, False, mode)
    assert week["target_trimp"] == pytest.approx(factor * 210) and week["capped"]
    low = T.week_target(db(), D, 5, 1, False, mode)
    assert low["cap_trimp"] > low["target_trimp"] - 0.1
    small = T.week_target(db(), D, 0.1, 10, False, mode)
    assert not small["capped"] and small["target_trimp"] == small["formula_trimp"]


def test_gap_week_floor_is_the_eight_week_median():
    con = db()
    con.execute("UPDATE derived_daily_load SET trimp=60 WHERE date_local<?", ((D - timedelta(weeks=4)).isoformat(),))
    con.execute("UPDATE derived_daily_load SET trimp=0 WHERE date_local>=?", ((D - timedelta(weeks=3)).isoformat(),))
    con.execute("DELETE FROM derived_daily_load WHERE date_local<?", ((D - timedelta(weeks=8)).isoformat(),))
    for i in range(36, 57):
        con.execute("INSERT INTO derived_daily_load(date_local,trimp,ctl) VALUES (?,60,40)", ((D - timedelta(days=i)).isoformat(),))
    week = T.week_target(con, D, 5, 40, False)
    weeks = [0, 0, 0, 210, 420, 420, 420, 420]
    assert week["cap_trimp"] == pytest.approx(max(1.15 * sum(weeks[:4]) / 4, (210 + 420) / 2))


def test_a_small_remainder_goes_to_fewer_days_and_an_empty_plan_says_why():
    con = db()
    tuesday = D + timedelta(days=1)
    target = T.build_plan(con, tuesday, snapshot(MAINTAIN))["weeks"][0]["target_trimp"]
    con.execute("INSERT INTO derived_daily_load(date_local,trimp,ctl) VALUES (?,?,40)", (D.isoformat(), target - 60))
    got = T.build_plan(con, tuesday, snapshot(MAINTAIN))
    this_week = [w for w in got["workouts"] if w["date"] < "2026-04-06"]
    assert len(this_week) == 1 and this_week[0]["minutes"] >= 30
    assert_never_over_target(got)
    full = db()
    full.execute("DELETE FROM derived_session_features WHERE strftime('%w', date_local) != '2'")
    full.execute("INSERT INTO derived_session_features SELECT date_local,sport,duration_s,trimp_banister FROM derived_session_features")
    full.execute("INSERT INTO derived_daily_load(date_local,trimp,ctl) VALUES (?,9000,40)", (D.isoformat(),))
    empty = T.build_plan(full, D, snapshot(MAINTAIN))          # Monday: the horizon is this week only
    assert empty["workouts"] == [] and empty["reason"] == "week_done" and empty["reason_text"]

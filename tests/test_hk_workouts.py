"""HealthKit workouts count toward load unless a canonical session already covers them."""
from datetime import date, datetime, timezone

import pytest

import app.hubanalytics.l2 as l2
from app.hubanalytics.hk_workouts import extra_trimp, healthkit_extra_sessions

START = datetime(2026, 11, 24, 0, 31, tzinfo=timezone.utc)   # 08:31 Singapore


def _workout(start=START, duration=2128.0, hr=148.0, uid="w1", deleted=False):
    t = start.timestamp()
    return ("HKWorkoutTypeIdentifier", {"id": uid, "start": t, "end": t + duration + 350, "timezone": "Asia/Singapore",
                                       "deleted": deleted,
                                       "attributes": {"activityType": 37, "durationSeconds": duration,
                                                      "HKQuantityTypeIdentifierHeartRate.average": hr,
                                                      "HKQuantityTypeIdentifierHeartRate.maximum": 179.0}})


@pytest.fixture
def bodies(monkeypatch):
    holder = {"items": []}
    monkeypatch.setattr(l2, "healthkit_current_bodies", lambda connection, types: holder["items"])
    return holder


def test_uncovered_run_is_added_with_local_date_and_trimp(bodies):
    bodies["items"] = [_workout()]
    extra = healthkit_extra_sessions(None, [], date(2026, 11, 24))
    assert len(extra) == 1 and extra[0]["date_local"] == "2026-11-24"
    assert extra_trimp(extra[0], {"hr_rest": 55, "hr_max": 190, "k": 1.92}) > 30


def test_workout_covered_by_garmin_or_intervals_session_is_not_double_counted(bodies):
    bodies["items"] = [_workout()]
    garmin = {"date_local": "2026-11-24", "start_time_utc": "2026-11-24T00:30:00+00:00", "duration_s": 2500}
    assert healthkit_extra_sessions(None, [garmin], date(2026, 11, 24)) == []


def test_session_without_clock_time_matches_by_day_and_duration(bodies):
    bodies["items"] = [_workout()]
    stub = {"date_local": "2026-11-24", "start_time_utc": None, "duration_s": 2200}
    assert healthkit_extra_sessions(None, [stub], date(2026, 11, 24)) == []
    other = {"date_local": "2026-11-24", "start_time_utc": None, "duration_s": 6000}
    assert len(healthkit_extra_sessions(None, [other], date(2026, 11, 24))) == 1


def test_short_deleted_and_future_workouts_are_ignored(bodies):
    bodies["items"] = [_workout(duration=120.0, uid="a"), _workout(uid="b", deleted=True)]
    assert healthkit_extra_sessions(None, [], date(2026, 11, 24)) == []
    bodies["items"] = [_workout()]
    assert healthkit_extra_sessions(None, [], date(2026, 11, 23)) == []

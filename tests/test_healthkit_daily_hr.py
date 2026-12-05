import json
import math
import sqlite3
from contextlib import closing
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import pytest

from app.hubanalytics import l2
from scripts.bench_healthkit_daily import INSERT, init_raw, legacy_daily

APPLE = "com.apple.health.watch"
OTHER = "com.example.tracker"


@pytest.fixture
def raw_db(tmp_path):
    with closing(sqlite3.connect(tmp_path / "synthetic.sqlite3")) as connection:
        init_raw(connection)
        yield connection


def add(connection, typ, ident, start, source=APPLE, *, snapshot="first", part=0, expected=1, **body):
    body.update(id=ident, start=start, source={"bundle": source})
    connection.execute(INSERT, (typ, ident, part, snapshot, snapshot, expected, json.dumps(body)))


def test_daily_matches_bulk_read(raw_db):
    first = datetime(2026, 3, 5)
    for i in range(8):
        zone = "America/New_York" if i < 5 else "Asia/Hong_Kong"
        wake = (first + timedelta(days=i)).replace(hour=7, tzinfo=ZoneInfo(zone))
        end = wake.timestamp() + 0.25
        start = end - 8 * 3600
        prefix = f"night-{i}"
        for label, a, b, category in (
                ("bed", start - 900, end, 0), ("first", start, start + 3600, 4),
                ("awake", start + 3600, start + 3900, 2), ("second", start + 3900, end, 5),
                ("nap", end + 3600, end + 4800, 3)):
            add(raw_db, l2.HK_SLEEP, f"{prefix}-{label}", a, end=b, categoryValue=category, timezone=zone)
        add(raw_db, l2.HK_SLEEP, f"{prefix}-other", start - 3600, OTHER, end=end + 3600,
            categoryValue=1, metadata={"HKTimeZone": zone})
        for j in range(9):
            add(raw_db, l2.HK_HR, f"{prefix}-hr-{j}", end - 60 * (j + 1), value=50 + j)
        # Inclusive onset is the tenth eligible sample, just below the exclusive offset is the eleventh.
        add(raw_db, l2.HK_HR, f"{prefix}-onset", start, value=43)
        add(raw_db, l2.HK_HR, f"{prefix}-before-offset", math.nextafter(end, -math.inf), value=44)
        for label, time in (("pre-onset", math.nextafter(start, -math.inf)), ("offset", end),
                            ("gap", start + 3600), ("nap", end + 3610), ("outside", end + 7200)):
            add(raw_db, l2.HK_HR, f"{prefix}-{label}", time, value=25)
        add(raw_db, l2.HK_HR, f"{prefix}-third-party", start, OTHER, value=25)
        add(raw_db, l2.HK_HR, f"{prefix}-string", str(start), value=25)
        add(raw_db, l2.HK_HR, f"{prefix}-invalid-bpm", start, value=10)
        # Newest complete version is outside; an even newer incomplete one cannot resurrect the old one.
        add(raw_db, l2.HK_HR, f"{prefix}-moved", start, value=25)
        add(raw_db, l2.HK_HR, f"{prefix}-moved", end + 7200, value=25, snapshot="second")
        add(raw_db, l2.HK_HR, f"{prefix}-moved", start, value=25, snapshot="partial", expected=2)
        # An incomplete replacement outside does not hide an existing complete sample inside.
        add(raw_db, l2.HK_HR, f"{prefix}-retained", start, value=45)
        add(raw_db, l2.HK_HR, f"{prefix}-retained", end + 7200, value=25, snapshot="partial", expected=2)
        add(raw_db, l2.HK_HR, f"{prefix}-deleted", start, value=25)
        raw_db.execute("INSERT INTO healthkit_raw_tombstones(type, uuid) VALUES (?, ?)",
                       (l2.HK_HR, f"{prefix}-deleted"))
        for suffix, value in (("RestingHeartRate", 60), ("StepCount", 150), ("BodyMass", 64), ("BloodGlucose", 100)):
            add(raw_db, l2.HK + suffix, f"{prefix}-{suffix}", end, value=value, timezone=zone)

    old = legacy_daily(raw_db, "America/New_York")
    new = l2.healthkit_daily(raw_db, "America/New_York")
    assert new == old
    daily, glucose = new
    assert len(daily) == len(glucose) == 8
    assert any("sleep_sri" in fields for fields in daily.values())
    for fields in daily.values():
        assert fields["sleeping_hr_min"] == (43.0, APPLE + "+heart_rate")
        assert fields["sleeping_hr"] == (51.5, APPLE + "+heart_rate")
        assert fields["sleep_waso_s"] == (300.0, APPLE)
        assert fields["resting_hr"] == (60.0, APPLE)


def test_only_hr_inside_sleep_is_decoded(raw_db, monkeypatch):
    start = datetime(2026, 1, 1, tzinfo=ZoneInfo("UTC")).timestamp()
    add(raw_db, l2.HK_SLEEP, "sleep", start, end=start + 3600, categoryValue=3)
    for i in range(400):
        add(raw_db, l2.HK_HR, f"outside-{i}", start + (i - 200) * 86400 + 7200, value=90)
    for i in range(12):
        add(raw_db, l2.HK_HR, f"inside-{i}", start + i * 30, value=50)
    load = json.loads
    parsed = []

    def count(body, *args, **kwargs):
        result = load(body, *args, **kwargs)
        parsed.append(result["id"])
        return result

    with monkeypatch.context() as mp:
        mp.setattr(l2.json, "loads", count)
        daily, _ = l2.healthkit_daily(raw_db, "UTC")
    assert next(iter(daily.values()))["sleeping_hr"] == (50, APPLE + "+heart_rate")
    assert sorted(parsed) == sorted(["sleep", *(f"inside-{i}" for i in range(12))])


def test_missing_raw_tables_still_return_empty(tmp_path):
    with closing(sqlite3.connect(tmp_path / "no-raw.sqlite3")) as connection:
        assert l2.healthkit_daily(connection, "UTC") == ({}, {})

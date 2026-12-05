import json
import sqlite3
from datetime import timedelta, timezone

from app import strava_time_fix as F
from app.reconcile import canonical_activities, parse_local, parse_utc


def db():
    con = sqlite3.connect(":memory:")
    con.executescript("""
    CREATE TABLE activities(id INTEGER PRIMARY KEY, source_system TEXT, source_record_id TEXT, source_revision TEXT DEFAULT '1',
      activity_type TEXT, start_time_utc TEXT, start_time_local TEXT, duration_s REAL, distance_m REAL, elevation_gain_m REAL,
      average_power_w REAL, normalized_power_w REAL, average_hr_bpm REAL, max_hr_bpm REAL, average_cadence_rpm REAL,
      quality_flags TEXT DEFAULT '[]');
    CREATE TABLE activity_streams(id INTEGER PRIMARY KEY, activity_id INTEGER, stream_name TEXT, values_json TEXT);
    CREATE TABLE canonical_activity_groups(id INTEGER PRIMARY KEY, status TEXT, evidence_json TEXT);
    CREATE TABLE canonical_activity_members(group_id INTEGER, activity_id INTEGER);
    CREATE TABLE canonical_activity_fields(group_id INTEGER, field_name TEXT, value_json TEXT, source_activity_id INTEGER);
    CREATE TABLE source_payloads(id INTEGER PRIMARY KEY, content_hash TEXT);
    INSERT INTO source_payloads VALUES (1,'raw');
    """)
    return con


def add(con, aid, utc, local, source="strava_export", group=None, flags="[]"):
    con.execute("INSERT INTO activities(id,source_system,source_record_id,activity_type,start_time_utc,start_time_local,"
                "duration_s,quality_flags) VALUES (?,?,?,'cycling',?,?,3600,?)", (aid, source, str(aid), utc, local, flags))
    group = group or aid
    con.execute("INSERT OR IGNORE INTO canonical_activity_groups VALUES (?,'resolved','{}')", (group,))
    con.execute("INSERT INTO canonical_activity_members VALUES (?,?)", (group, aid))


def stream(con, aid, name, values):
    con.execute("INSERT INTO activity_streams(activity_id,stream_name,values_json) VALUES (?,?,?)",
                (aid, name, json.dumps(values)))


def row(con, aid):
    return con.execute("SELECT start_time_utc, start_time_local, quality_flags FROM activities WHERE id=?", (aid,)).fetchone()


def sample():
    con = db()
    add(con, 1, "2026-03-09T23:00:00+00:00", "2026-03-09T23:00:00")               # 07:00 HK ride
    add(con, 2, "2028-03-02T15:42:52+00:00", "2021-12-04T04:29:28", flags='["catalog_time_conflict"]')
    stream(con, 2, "timestamp", ["2021-12-04 04:29:28+00:00"])
    add(con, 3, "unknown", "2025-01-01T20:00:00")
    add(con, 4, "2026-05-01T05:00:00+00:00", "2026-05-01T05:00:00", group=40)     # peer says +09:00
    add(con, 5, "2026-05-01T05:00:00+00:00", "2026-05-01T14:00:00", source="garmin_fit", group=40)
    add(con, 6, "2026-06-01T08:00:00+00:00", "2026-06-01T08:00:00")
    stream(con, 6, "position_long", [None, int(-18 / 180 * 2 ** 31)])
    con.execute("INSERT INTO canonical_activity_fields VALUES (1,'start_time_local','\"2026-03-09T23:00:00\"',1)")
    con.commit()
    return con


def assert_local_is_converted_utc(con):
    """Guard for the whole class: a fixed row's local time is its UTC start in a real time zone."""
    for utc, local, zone in con.execute("SELECT new_utc, new_local, zone_basis FROM strava_time_fix_log"):
        offset = parse_local(local) - parse_utc(utc).replace(tzinfo=None)
        assert timedelta(hours=-12) <= offset <= timedelta(hours=14) and offset.total_seconds() % 900 == 0
        if zone in ("default_zone", "gps_home_range"):
            assert offset == timedelta(hours=8)


def test_apply_converts_repairs_and_is_idempotent():
    con = sample()
    dry = F.summary(F.plan(con))
    assert dry["rows"] == 5 and row(con, 1)[1] == "2026-03-09T23:00:00"
    done = F.apply(con)
    assert done["utc_basis"] == {"stored": 3, "first_stream_timestamp": 1, "export_date": 1}
    assert row(con, 1)[:2] == ("2026-03-09T23:00:00+00:00", "2026-03-10T07:00:00")
    assert row(con, 2)[:2] == ("2021-12-04T04:29:28+00:00", "2021-12-04T12:29:28")
    assert row(con, 3)[:2] == ("2025-01-01T20:00:00+00:00", "2025-01-02T04:00:00")
    assert row(con, 4)[1] == "2026-05-01T14:00:00"
    assert row(con, 6)[1] == "2026-06-01T07:00:00" and "zone_approximate" in row(con, 6)[2]
    assert row(con, 5)[1] == "2026-05-01T14:00:00" and F.FIX_FLAG not in row(con, 5)[2]
    assert con.execute("SELECT value_json FROM canonical_activity_fields").fetchone()[0] == '"2026-03-10T07:00:00"'
    assert con.execute("SELECT * FROM source_payloads").fetchall() == [(1, "raw")]
    assert_local_is_converted_utc(con)
    assert F.apply(con)["rows"] == 0 and row(con, 1)[1] == "2026-03-10T07:00:00"


def test_fixed_local_date_is_trusted_by_the_canonical_view():
    con = sample()
    F.apply(con)
    dates = {r["activity_id"]: (r["date_local"], r["flags"]) for r in canonical_activities(con)}
    assert dates[1][0] == "2026-03-10" and "date_from_utc" not in dates[1][1]
    assert dates[6][0] == "2026-06-01"


def test_revert_restores_everything():
    con = sample()
    before = list(con.iterdump())
    F.apply(con)
    assert F.revert(con) == 5
    after = [line for line in con.iterdump() if "strava_time_fix_log" not in line]
    assert after == before

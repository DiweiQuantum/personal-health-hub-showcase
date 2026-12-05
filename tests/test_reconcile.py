"""Incremental cross-source reconciliation and canonical activities (2026-11-22)."""
import json
from pathlib import Path

import pytest

from app.db import Database
from app.reconcile import canonical_activities, merge_duplicate_groups, reconcile_new


@pytest.fixture
def db(tmp_path: Path):
    database = Database(tmp_path / "hub.sqlite3")
    database.initialize()
    yield database.connection
    database.close()


def add(con, source, record, start_utc, *, local=None, duration=3600.0, distance=30000.0, hr=None, power=None):
    cur = con.execute(
        "INSERT INTO activities(source_system, source_record_id, source_revision, activity_type, start_time_utc,"
        " start_time_local, duration_s, distance_m, average_hr_bpm, average_power_w) VALUES (?,?,?,?,?,?,?,?,?,?)",
        (source, record, "r1", "ride", start_utc, local, duration, distance, hr, power))
    con.commit()
    return cur.lastrowid


def group_of(con, activity_id):
    return con.execute("SELECT group_id, reason FROM canonical_activity_members WHERE activity_id=?", (activity_id,)).fetchone()


def test_singleton_then_cross_source_join(db):
    a = add(db, "intervals_icu", "i1", "2026-10-01T00:00:00Z", local="2026-10-01T08:00:00")
    assert reconcile_new(db) == {"examined": 1, "joined": 0, "singletons": 1, "ambiguous": 0}
    b = add(db, "garmin_fit", "g1", "2026-10-01T00:00:10+00:00", local="2026-10-01 08:00:10",
            duration=3620.0, distance=30200.0, hr=140.0, power=180.0)
    assert reconcile_new(db) == {"examined": 1, "joined": 1, "singletons": 0, "ambiguous": 0}
    assert group_of(db, a)[0] == group_of(db, b)[0]
    assert group_of(db, b)[1] == "incremental_match"
    assert reconcile_new(db)["examined"] == 0  # idempotent


@pytest.mark.parametrize("start,duration,distance", [
    ("2026-10-01T00:02:10+00:00", 3600.0, 30000.0),   # start beyond 120 s
    ("2026-10-01T00:00:00+00:00", 3600.0, 31000.0),   # distance off by > 1 %
    ("2026-10-01T00:00:20+00:00", 3600.0, None),      # no distance: v3 rule, start beyond 15 s
    ("2026-10-01T00:00:00+00:00", 3700.0, None),      # no distance: v3 rule, duration off by > 1 %
])
def test_outside_tolerance_is_not_merged(db, start, duration, distance):
    add(db, "intervals_icu", "i1", "2026-10-01T00:00:00Z", distance=None if distance is None else 30000.0)
    reconcile_new(db)
    b = add(db, "garmin_fit", "g1", start, duration=duration, distance=distance)
    assert reconcile_new(db)["singletons"] == 1
    assert group_of(db, b)[1] == "singleton"


def test_elapsed_vs_moving_time_with_same_start_and_distance_is_merged(db):
    # 2026-10-01: Garmin elapsed 4 h 40, intervals.icu moving 3 h 56, same start and 75.5 km
    a = add(db, "intervals_icu", "i1", "2026-09-30T23:47:51Z", local="2026-10-01T07:47:51", duration=14188.0, distance=75519.0)
    reconcile_new(db)
    b = add(db, "garmin_fit", "g1", "2026-09-30T23:47:51+00:00", duration=16775.0, distance=75519.0)
    assert reconcile_new(db)["joined"] == 1 and group_of(db, a)[0] == group_of(db, b)[0]


def test_same_source_duplicate_upload_is_merged(db):
    add(db, "strava_export", "s1", "2025-05-12T00:00:00+00:00", duration=3452.0, distance=19400.0)
    reconcile_new(db)
    add(db, "strava_export", "s2", "2025-05-12T00:01:29+00:00", duration=3383.0, distance=19450.0)
    assert reconcile_new(db)["joined"] == 1


def _singleton(db, activity_id, key):
    db.execute("INSERT INTO canonical_activity_groups(group_key, rule_version, evidence_json, status) VALUES (?,?,?,?)",
               (key, "reconciliation-v3", "{}", "resolved"))
    gid = db.execute("SELECT last_insert_rowid()").fetchone()[0]
    db.execute("INSERT INTO canonical_activity_members VALUES (?, ?, 'single', 'singleton')", (gid, activity_id))
    row = db.execute("SELECT duration_s FROM activities WHERE id=?", (activity_id,)).fetchone()
    db.execute("INSERT INTO canonical_activity_fields(group_id, field_name, value_json, source_activity_id, source_system, reason)"
               " VALUES (?,?,?,?,?,?)", (gid, "duration_s", json.dumps(row[0]), activity_id, "x", "{}"))
    db.commit()
    return gid


def test_merge_duplicate_groups_left_split_by_v3(db):
    i = add(db, "intervals_icu", "i1", "2026-09-30T23:47:51Z", local="2026-10-01T07:47:51", duration=14188.0, distance=75519.0)
    g = add(db, "garmin_fit", "g1", "2026-09-30T23:47:51+00:00", duration=16775.0, distance=75519.0, hr=157.0)
    s = add(db, "strava_export", "s1", "2026-09-30T23:47:51+00:00", local="2026-09-30T23:47:51", duration=16775.0, distance=75519.0)
    other = add(db, "strava_export", "s2", "2026-10-02T00:00:00+00:00", distance=20000.0)
    gi, gg, gs, go = (_singleton(db, a, f"k{a}") for a in (i, g, s, other))
    assert len(canonical_activities(db)) == 4
    dry = merge_duplicate_groups(db, apply=False)
    assert dry["merges"] == 1 and dry["groups_removed"] == 2 and len(canonical_activities(db)) == 4
    result = merge_duplicate_groups(db)
    assert result["detail"][0]["target"] == gg and result["detail"][0]["merged"] == sorted([gi, gs])
    rows = canonical_activities(db)
    assert len(rows) == 2
    ride = next(r for r in rows if r["members"] == 3)
    assert ride["source_system"] == "garmin_fit" and ride["duration_s"] == 16775.0
    assert ride["date_local"] == "2026-10-01"  # intervals local start, not Strava's UTC "local"
    status = dict(db.execute("SELECT id, status FROM canonical_activity_groups"))
    assert status[gi] == status[gs] == "merged" and status[gg] == status[go] == "resolved"
    assert merge_duplicate_groups(db)["merges"] == 0  # idempotent


def test_strava_only_and_garmin_without_local_are_dated_in_local_time(db):
    add(db, "strava_export", "s1", "2026-10-01T23:30:00+00:00", local="2026-10-01T23:30:00")
    add(db, "garmin_fit", "g1", "2026-10-03T22:00:00+00:00", distance=10000.0)
    add(db, "intervals_icu", "i1", "2026-10-05T23:30:00Z", local="2026-10-06T07:30:00", distance=40000.0)
    reconcile_new(db)
    dates = {r["source_system"]: (r["date_local"], r["flags"]) for r in canonical_activities(db)}
    assert dates["strava_export"] == ("2026-10-02", ["date_from_utc"])
    assert dates["garmin_fit"] == ("2026-10-04", ["date_from_utc"])
    assert dates["intervals_icu"] == ("2026-10-06", [])


def test_two_matching_groups_is_ambiguous_not_merged(db):
    add(db, "intervals_icu", "i1", "2026-10-01T00:00:00Z")
    add(db, "strava_export", "s1", "2026-10-01T00:00:05+00:00")
    # force them into separate groups (as if an earlier run had left them split)
    reconcile_new(db)
    groups = {r[0] for r in db.execute("SELECT group_id FROM canonical_activity_members")}
    assert len(groups) in (1, 2)
    if len(groups) == 1:  # the strava row joined the intervals group; split it for this test
        db.execute("DELETE FROM canonical_activity_members WHERE activity_id=2"); db.commit()
        db.execute("INSERT INTO canonical_activity_groups(group_key, rule_version, status) VALUES ('k2','t','resolved')")
        db.execute("INSERT INTO canonical_activity_members VALUES (last_insert_rowid(), 2, 'single', 'singleton')"); db.commit()
    g = add(db, "garmin_fit", "g1", "2026-10-01T00:00:02+00:00")
    assert reconcile_new(db)["ambiguous"] == 1
    status = db.execute("SELECT g.status FROM canonical_activity_groups g JOIN canonical_activity_members m ON m.group_id=g.id"
                        " WHERE m.activity_id=?", (g,)).fetchone()[0]
    assert status == "review_required"


def test_canonical_counts_each_session_once_and_prefers_garmin(db):
    add(db, "intervals_icu", "i1", "2026-10-01T00:00:00Z", local="2026-10-01T08:00:00")
    reconcile_new(db)
    add(db, "garmin_fit", "g1", "2026-10-01T00:00:03+00:00", local="2026-10-01 08:00:03", hr=140.0)
    add(db, "strava_export", "s1", "2026-10-02T00:00:00+00:00", local="2026-10-02T08:00:00")
    reconcile_new(db)
    rows = canonical_activities(db)
    assert len(rows) == 2
    assert rows[0]["members"] == 2 and rows[0]["date_local"] == "2026-10-01"
    assert rows[0]["source_system"] == "garmin_fit"


def test_review_required_split_component_collapses_to_one(db):
    ids = [add(db, s, r, "2026-10-03T00:00:00Z") for s, r in (("garmin_fit", "g"), ("intervals_icu", "i"), ("strava_export", "s"))]
    component = [f"{s}:{r}:r1" for s, r in (("garmin_fit", "g"), ("intervals_icu", "i"), ("strava_export", "s"))]
    for n, activity in enumerate(ids):
        db.execute("INSERT INTO canonical_activity_groups(group_key, rule_version, evidence_json, status) VALUES (?,?,?,?)",
                   (f"amb{n}", "reconciliation-v3", json.dumps({"ambiguous_component": component}), "review_required"))
        db.execute("INSERT INTO canonical_activity_members VALUES (last_insert_rowid(), ?, 'review', 'ambiguous_unmerged')", (activity,))
    db.commit()
    rows = canonical_activities(db)
    assert len(rows) == 1 and rows[0]["members"] == 3 and rows[0]["review_required"]
    assert rows[0]["source_system"] == "garmin_fit"


def test_corrupt_utc_uses_local_date_and_flags(db):
    add(db, "strava_export", "s1", "2028-03-02T15:42:52+00:00", local="2021-12-04T04:29:28")
    add(db, "intervals_icu", "i1", "unknown", local="2022-11-21T14:02:47", duration=None, distance=None)
    reconcile_new(db)
    rows = {r["source_system"]: r for r in canonical_activities(db)}
    assert rows["strava_export"]["date_local"] == "2021-12-04"
    assert rows["strava_export"]["start_time_utc"] is None and "utc_conflict" in rows["strava_export"]["flags"]
    assert "no_duration" in rows["intervals_icu"]["flags"]


def test_review_required_groups_are_merged_and_resolved(db):
    ids = [add(db, s, r, "2026-10-15T23:25:13Z", distance=29096.0) for s, r in (("garmin_fit", "g"), ("intervals_icu", "i"), ("strava_export", "s"))]
    component = [f"{s}:{r}:r1" for s, r in (("garmin_fit", "g"), ("intervals_icu", "i"), ("strava_export", "s"))]
    for n, activity in enumerate(ids):
        db.execute("INSERT INTO canonical_activity_groups(group_key, rule_version, evidence_json, status) VALUES (?,?,?,?)",
                   (f"amb{n}", "reconciliation-v3", json.dumps({"ambiguous_component": component}), "review_required"))
        db.execute("INSERT INTO canonical_activity_members VALUES (last_insert_rowid(), ?, 'review', 'ambiguous_unmerged')", (activity,))
    late = add(db, "intervals_icu", "i2", "2026-10-15T23:25:13Z", distance=29096.0)
    db.execute("INSERT INTO canonical_activity_groups(group_key, rule_version, evidence_json, status) VALUES ('amb9','v3','{}','review_required')")
    db.execute("INSERT INTO canonical_activity_members VALUES (last_insert_rowid(), ?, 'review', 'ambiguous_unmerged')", (late,))
    db.commit()
    assert len(canonical_activities(db)) == 2  # the late duplicate was counted twice
    assert merge_duplicate_groups(db)["groups_removed"] == 3
    rows = canonical_activities(db)
    assert len(rows) == 1 and rows[0]["members"] == 4 and not rows[0]["review_required"]


def test_intervals_stub_of_a_strava_activity_merges_by_id_and_never_represents(db):
    s = add(db, "strava_export", "10179873377", "2023-11-07T23:51:35+00:00", local="2023-11-07T23:51:35",
            duration=1800.0, distance=6000.0)
    stub = add(db, "intervals_icu", "10179873377", "unknown", local="2023-11-08T07:51:35", duration=None, distance=None)
    other = add(db, "intervals_icu", "i999", "unknown", local="2023-11-09T07:00:00", duration=None, distance=None)
    reconcile_new(db)
    assert len(canonical_activities(db)) == 3
    result = merge_duplicate_groups(db)
    assert result["groups_removed"] == 1
    rows = canonical_activities(db)
    assert len(rows) == 2
    merged = next(r for r in rows if r["members"] == 2)
    assert merged["activity_id"] == s and merged["source_system"] == "strava_export"
    assert merged["duration_s"] == 1800.0 and merged["date_local"] == "2023-11-08"
    assert merge_duplicate_groups(db)["merges"] == 0

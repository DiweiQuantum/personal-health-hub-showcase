"""Strava TCX sport correction (2026-11-23): catalog type wins for TCX/GPX, FIT untouched."""
import json
from pathlib import Path

from app.db import Database
from app.strava_type_fix import main


def _setup(tmp_path: Path):
    db = Database(tmp_path / "hub.sqlite3"); db.initialize()
    c = db.connection
    rows = [  # (strava id, stored type, file format)
        ("101", "running", "tcx"),   # really a ride
        ("102", "running", "tcx"),   # really a swim
        ("103", "running", "tcx"),   # really a run: unchanged
        ("104", "running", "fit"),   # FIT is trusted even if the catalog disagrees
        ("105", "ride", "gpx"),      # same sport class: unchanged
    ]
    for i, (rid, typ, fmt) in enumerate(rows, start=1):
        c.execute("INSERT INTO activities(id, source_system, source_record_id, activity_type, start_time_utc, start_time_local,"
                  " duration_s, quality_flags) VALUES (?,?,?,?,?,?,?,?)",
                  (i, "strava_export", rid, typ, f"2023-01-0{i}T00:00:00+00:00", f"2023-01-0{i} 08:00:00", 600, "[]"))
        c.execute("INSERT INTO source_payloads(id, source_system, category, source_record_id, fetched_at, content_hash,"
                  " schema_version, storage_ref) VALUES (?,?,?,?,?,?,?,?)",
                  (i, "strava_export", fmt, rid, "2026-10-25", f"h{i}", "v1", "x"))
        c.execute("INSERT INTO activity_file_fingerprints(activity_id, source_payload_id, raw_sha256, content_sha256, format)"
                  " VALUES (?,?,?,?,?)", (i, i, f"r{i}", f"c{i}", fmt))
    # a singleton canonical group whose activity_type was copied from activity 1
    gid = c.execute("INSERT INTO canonical_activity_groups(group_key, rule_version, evidence_json, status)"
                    " VALUES ('k1','v','{}','resolved')").lastrowid
    c.execute("INSERT INTO canonical_activity_members(group_id, activity_id, confidence, reason) VALUES (?,1,'high','singleton')", (gid,))
    c.execute("INSERT INTO canonical_activity_fields(group_id, field_name, value_json, source_activity_id, source_system, reason)"
              " VALUES (?,?,?,?,?,?)", (gid, "activity_type", '"running"', 1, "strava_export", "{}"))
    c.commit(); db.close()
    catalog = tmp_path / "activities.csv"
    catalog.write_text("活动 ID,活动日期,活动名称,活动类型\n101,d,n,骑行\n102,d,n,游泳\n103,d,n,跑步\n104,d,n,骑行\n105,d,n,骑行\n",
                       encoding="utf-8")
    return tmp_path / "hub.sqlite3", catalog


def _types(db_path):
    import sqlite3
    con = sqlite3.connect(db_path)
    out = {r[0]: (r[1], json.loads(r[2])) for r in con.execute("SELECT source_record_id, activity_type, quality_flags FROM activities")}
    con.close()
    return out


def test_dry_run_changes_nothing(tmp_path, capsys):
    db, catalog = _setup(tmp_path)
    assert main(["--db", str(db), "--catalog", str(catalog)]) == 0
    summary = json.loads(capsys.readouterr().out)
    assert summary["candidates"] == 2 and summary["by_change"] == {"running->cycling": 1, "running->swimming": 1}
    assert _types(db)["101"][0] == "running"


def test_apply_reclassifies_only_tcx_mismatches_and_flags_them(tmp_path, capsys):
    db, catalog = _setup(tmp_path)
    assert main(["--db", str(db), "--catalog", str(catalog), "--apply"]) == 0
    assert json.loads(capsys.readouterr().out)["updated"] == 2
    t = _types(db)
    assert t["101"] == ("cycling", ["type_from_catalog:running"])
    assert t["102"] == ("swimming", ["type_from_catalog:running"])
    import sqlite3
    con = sqlite3.connect(db)
    assert con.execute("SELECT value_json FROM canonical_activity_fields WHERE source_activity_id=1").fetchone()[0] == '"cycling"'
    con.close()
    assert t["103"][0] == "running" and t["104"][0] == "running" and t["105"][0] == "ride"
    # idempotent
    assert main(["--db", str(db), "--catalog", str(catalog), "--apply"]) == 0
    assert json.loads(capsys.readouterr().out)["candidates"] == 0

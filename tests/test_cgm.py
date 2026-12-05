"""One glucose series from two sources, 48 h look-back, recompute on backfill, display-only gaps, silent sources."""
import base64
import hashlib
import json
import sqlite3
import uuid
from datetime import date, datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import pytest
from fastapi.testclient import TestClient

from app.hubanalytics import cgm_refresh, fueling, glucose, jobs, weekly_review
from app.hubanalytics.features import merge_cgm_sources
from app.main import create_app
from app.nightscout_ingest import run as ingest
from app.raw_archive import RawArchive
from test_fueling import START as RIDE_START, db as ride_db
from test_nightscout_ingest import env, entries  # noqa: F401  (fixture)

HKG = "HKQuantityTypeIdentifierBloodGlucose"
ZONE = ZoneInfo("Asia/Hong_Kong")


def series(start, n, value=100.0, step=300, offset=0.0):
    return [(start + i * step + offset, value) for i in range(n)]


def test_same_reading_is_counted_once_and_keeps_both_sources():
    hk = series(0, 20)
    ns = series(0, 10, 102.0, offset=150) [:0] + [(t + 60, 102.5) for t, _ in hk[:10]] + [(20 * 300 + 400, 100.0)]
    marks, stats = {}, {}
    merged, used = merge_cgm_sources({"healthkit:a": hk, "nightscout:a": ns}, marks=marks, stats=stats)
    assert len(merged) == 21 and used == ["healthkit:a", "nightscout:a"]
    assert stats == {"duplicates": 10, "conflicts": 0, "added": 1}
    assert marks[0] == ["healthkit:a", "nightscout:a"] and marks[19 * 300] == ["healthkit:a"] and marks[20 * 300 + 400] == ["nightscout:a"]
    # exactly the limits count as the same reading; beyond the value limit the reading already taken stands
    edge = [(t + 150, v + 3.0) for t, v in hk[:6]] + [(t + 10, v + 3.1) for t, v in hk[6:7]] + [(t, v) for t, v in hk[7:15]]
    stats = {}
    merged, _ = merge_cgm_sources({"healthkit:a": hk, "nightscout:a": edge}, stats=stats)
    assert stats == {"duplicates": 14, "conflicts": 1, "added": 0} and merged == hk


def test_priority_is_by_completeness_unless_configured(monkeypatch):
    hk, ns = series(0, 20, 100.0), [(t, 101.0) for t, _ in series(0, 12)]
    assert merge_cgm_sources({"healthkit:a": hk, "nightscout:a": ns})[0][0][1] == 100.0
    monkeypatch.setenv("PERSONAL_HEALTH_HUB_CGM_PRIORITY", "nightscout,healthkit")
    merged, used = merge_cgm_sources({"healthkit:a": hk, "nightscout:a": ns})
    assert used[0] == "nightscout:a" and merged[0][1] == 101.0 and len(merged) == 20


def test_look_back_is_48_hours_idempotent_and_archives_only_news(env):  # noqa: F811
    db, secret, tmp = env
    now = datetime(2026, 11, 22, 12, 0, tzinfo=timezone.utc)
    recent = int(now.timestamp() * 1000) - 3600_000
    sent, calls = entries(6, recent), []

    def fetch(url, headers):
        calls.append(url)
        return sent
    raw = RawArchive(tmp / "raw")
    ingest(db, secret_file=secret, raw_archive=raw, fetch=fetch, now=now)
    again = ingest(db, secret_file=secret, raw_archive=raw, fetch=fetch, now=now)
    assert again["new"] == 0 and again["raw_archived"] == 0 and "refreshed" not in again
    assert f"%24gte%5D={int((now.timestamp() - 48 * 3600) * 1000)}&" in calls[1]
    # a reading backfilled 20 hours into the past is picked up although newer ones are stored
    sent = sent + [{"_id": "late", "date": recent - 20 * 3600_000, "sgv": 88, "type": "sgv", "device": "Ottai"}]
    third = ingest(db, secret_file=secret, raw_archive=raw, fetch=fetch, now=now)
    assert third["new"] == 1 and third["raw_archived"] == 1 and "refresh_error" not in third and third["refreshed"]["rides_touched"] == 0
    # after a silence longer than the look-back it starts an hour before the newest stored reading
    later = now + timedelta(days=5)
    ingest(db, secret_file=secret, fetch=fetch, now=later)
    assert f"%24gte%5D={int((recent / 1000 + 5 * 300 - 3600) * 1000)}&" in calls[-1]


def hub(tmp_path):
    app = create_app(tmp_path / "hub.sqlite3", read_token="k")
    con = app.state.database.connection
    with con:
        jobs.ensure_tables(con)
        from app.hubanalytics import l2
        l2.ensure_tables(con)
        con.execute("CREATE TABLE IF NOT EXISTS cgm_readings(source_system TEXT NOT NULL, source_record_id TEXT NOT NULL, t REAL NOT NULL,"
                    " mg_dl REAL NOT NULL, device TEXT, direction TEXT, payload_sha256 TEXT NOT NULL, ingested_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,"
                    " PRIMARY KEY(source_system, source_record_id))")
    return app, con


def add_ns(con, t, value):
    con.execute("INSERT INTO cgm_readings(source_system,source_record_id,t,mg_dl,device,payload_sha256) VALUES ('nightscout',?,?,?,'Ottai','x')",
                (f"n{t}", t, value))


def test_backfill_into_a_ride_window_redoes_the_day_and_its_weekly_review(tmp_path):
    app, con = hub(tmp_path)
    day = date(2026, 11, 18)
    start = datetime(2026, 11, 18, 0, 10, tzinfo=ZONE)                    # a ride just after midnight
    with con:
        con.execute("INSERT INTO derived_daily_health(date_local,sessions,resting_hr,sources_json,params_hash,algorithm_version,computed_at)"
                    " VALUES (?,1,55,'{\"resting_hr\":\"x\"}','p','a','c')", (day.isoformat(),))
        con.execute("INSERT INTO derived_daily_health(date_local,sessions,sources_json,params_hash,algorithm_version,computed_at)"
                    " VALUES (?,0,'{}','p','a','c')", ((day - timedelta(days=1)).isoformat(),))
        con.execute("INSERT INTO derived_session_features(activity_id,date_local,start_time_utc,sport,duration_s,hr_s,power_s,flags_json,"
                    "input_fingerprint,algorithm_version,params_hash,computed_at) VALUES (1,?,?,'ride',3600,0,0,'[]','f','a','p','c')",
                    (day.isoformat(), start.astimezone(timezone.utc).isoformat()))
    before_midnight = (start - timedelta(minutes=40)).timestamp()          # belongs to the 17th, inside the ride's window
    days, rides = cgm_refresh.affected(con, [before_midnight], date(2026, 11, 26))
    assert days == {day - timedelta(days=1), day} and rides == 1
    assert cgm_refresh.affected(con, [before_midnight - 7200], date(2026, 11, 26))[1] == 0
    with con:
        for i in range(24):
            add_ns(con, start.timestamp() + i * 300, 60 if i < 3 else 110)
    weekly_review.build_review(con, date(2026, 11, 16))
    con.execute("UPDATE weekly_reviews SET notified_at='sent', text='old'")
    con.commit()
    got = cgm_refresh.run(tmp_path / "hub.sqlite3", days)
    assert got == {"days": 2, "weeks": 1} == cgm_refresh.run(tmp_path / "hub.sqlite3", days)       # idempotent
    row = con.execute("SELECT glucose_n, tbr_70, resting_hr, sources_json FROM derived_daily_health WHERE date_local=?", (day.isoformat(),)).fetchone()
    assert row[0] == 24 and row[1] == pytest.approx(12.5) and row[2] == 55 and "glucose" in json.loads(row[3]) and "resting_hr" in json.loads(row[3])
    text, sent = con.execute("SELECT text, notified_at FROM weekly_reviews").fetchone()
    assert text != "old" and sent == "sent"
    app.state.database.close()


def test_a_healthkit_upload_queues_the_days_and_the_worker_followup_runs_them(tmp_path, monkeypatch):
    monkeypatch.setenv("HEALTHKIT_INGESTION_TOKEN", "synthetic-upload-token")
    first, con = hub(tmp_path)
    first.state.database.close()
    app = create_app(tmp_path / "hub.sqlite3", read_token="k", enable_raw=True)
    con, worker = app.state.database.connection, app.state.energy_worker
    now = datetime.now(ZONE)
    with con:
        con.execute("INSERT INTO derived_daily_health(date_local,sessions,sources_json,params_hash,algorithm_version,computed_at)"
                    " VALUES (?,0,'{}','p','a','c')", (now.date().isoformat(),))
    uid = str(uuid.uuid4())
    record = {"schemaVersion": 1, "id": uid, "typeID": HKG, "kind": "quantity", "part": 0, "recordVersion": 1,
              "snapshotHash": "a" * 64, "snapshotParts": 1, "start": now.timestamp() - 60, "end": now.timestamp() - 60, "value": 105.0,
              "canonicalUnit": "mg/dL", "source": {"name": "Synthetic", "bundle": "com.synthetic.cgm", "osVersion": "1"}, "metadata": {},
              "attributes": {}, "points": [], "deleted": False, "privateLocation": False}
    body, request = json.dumps([record]).encode(), str(uuid.uuid4())
    reply = TestClient(app).post("/api/v1/healthkit/raw-batches", headers={"X-HealthKit-Token": "synthetic-upload-token", "X-Request-ID": request},
                                 json={"schema_version": 1, "request_id": request, "payload_sha256": hashlib.sha256(body).hexdigest(),
                                       "payload_base64": base64.b64encode(body).decode()})
    assert reply.status_code == 200 and reply.json()["committed"], reply.text
    assert [r[0] for r in con.execute("SELECT date_local FROM cgm_refresh_jobs")] == [datetime.fromtimestamp(now.timestamp() - 60, ZONE).date().isoformat()]
    later = now.timestamp() + 3600
    assert worker.followup(str(tmp_path / "hub.sqlite3"), later) is True
    assert con.execute("SELECT glucose_n FROM derived_daily_health WHERE date_local=?", (now.date().isoformat(),)).fetchone()[0] == 1
    assert con.execute("SELECT count(*) FROM cgm_refresh_jobs").fetchone()[0] == 0
    app.state.database.close()


def test_gaps_are_reported_but_never_computed_with():
    times = [0, 300, 600, 1500, 1800, 4000, 4300]
    got = glucose.gaps(times, 0, 4300)
    assert [(g["from"], g["to"], g["kind"]) for g in got] == [(600, 1500, "interpolated"), (1800, 4000, "missing")]
    assert glucose.gaps([600, 900], 0, 3600) == [{"from": 900, "to": 3600, "minutes": 45, "kind": "missing"}]
    assert glucose.gaps([600, 900], 300, 1200) == []
    # a short hole between two low readings adds no low minutes and no lower minimum
    points = [(5.0, 100.0), (10.0, 60.0), (25.0, 60.0), (29.0, 100.0)]
    filled = fueling.ride_metrics(points, 30, 5)
    # each low reading counts for itself only (5 and 4 minutes); the 15 minutes between them are not filled in
    assert filled["during_min"] == 60.0 and filled["low_minutes"] == 9.0


def test_the_ride_payload_lists_its_gaps():
    con = ride_db(gap=True)
    got = fueling.ride_glucose(con, 1)
    assert got["gaps"] == [{"from_minute": 10, "to_minute": 90, "minutes": 80, "kind": "missing"}]
    assert all(not 10 < p["minute"] < 90 for p in got["glucose"])                  # nothing is invented
    assert got["ride"]["covered"] is False


def test_a_silent_source_is_announced(tmp_path):
    app, con = hub(tmp_path)
    now = datetime(2026, 11, 26, 4, 0, tzinfo=timezone.utc)
    assert glucose.stale_sources(con, now) == []                                   # never delivered: no notice
    with con:
        add_ns(con, now.timestamp() - 61 * 3600, 100)
    notice = glucose.stale_sources(con, now)
    assert notice[0]["message"] == "Nightscout 已 61 小时没有新数据" and notice[0]["hours"] == 61
    assert glucose.glucose_readings(con, 24, now)["stale_sources"] == notice
    with con:
        add_ns(con, now.timestamp() - 5 * 3600, 100)
    assert glucose.stale_sources(con, now) == []
    app.state.database.close()

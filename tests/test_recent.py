"""Windowed recompute equals the full L2 computation, and uploads trigger it without touching the ACK."""
import math
import sqlite3
import threading
import time
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

import pytest
from fastapi.testclient import TestClient

from app.checkin import today_hkt
from app.cli import daily_compute
from app.hubanalytics import health_refresh as H
from app.hubanalytics import jobs, l2, recent
from app.main import create_app
from test_raw_batch_limit_500 import TOKEN, post, record

ZONE = ZoneInfo("Asia/Singapore")
APPLE = {"name": "Watch", "bundle": "com.apple.health.synthetic", "osVersion": "27.0"}


def at(day: date, hour: int, minute: int = 0) -> float:
    return datetime(day.year, day.month, day.day, hour, minute, tzinfo=ZONE).timestamp()


def sample(n, typ, start, end=None, value=None, **extra):
    base = dict(record(n), typeID=typ, start=start, end=start if end is None else end, value=value, source=APPLE, **extra)
    return base


def night(n, day, hours=7.0):
    start = at(day - timedelta(days=1), 23)
    return sample(n, l2.HK_SLEEP, start, start + hours * 3600, kind="category", canonicalUnit=None, categoryValue=3)


def history(today, days=30):
    out, n = [], 1
    for i in range(days, 0, -1):
        day = today - timedelta(days=i)
        out.append(night(n, day, 7 + (i % 3) * .5))
        out.append(sample(n + 1, H.HK_HRV, at(day, 5), value=55.0 + i % 5, canonicalUnit="ms"))
        out.append(sample(n + 2, H.HK_RHR, at(day, 6), value=52.0 + i % 3, canonicalUnit="count/min"))
        out.append(sample(n + 3, "HKQuantityTypeIdentifierStepCount", at(day, 12), value=4000.0, canonicalUnit="count"))
        n += 4
    return out


@pytest.fixture
def served(tmp_path, monkeypatch):
    monkeypatch.setenv("HEALTHKIT_INGESTION_TOKEN", TOKEN)
    app = create_app(tmp_path / "hub.sqlite3", enable_raw=True, read_token="fixture")
    db = app.state.database.connection
    today = today_hkt()
    client = TestClient(app)            # no lifespan: the worker is driven by hand
    response, _, _ = post(client, history(today))
    assert response.status_code == 200, response.text
    jobs.compute(db, today)
    assert l2.compute_l2  # full computation ran inside jobs.compute
    with db:
        db.execute("DELETE FROM energy_refresh_jobs")
        db.execute("DELETE FROM health_refresh_jobs")
    yield app, client, db, today
    app.state.database.close()


def health(db, day):
    cursor = db.execute("SELECT * FROM derived_daily_health WHERE date_local=?", (day.isoformat(),))
    row = cursor.fetchone()
    if row is None:
        return None
    return {c[0]: v for c, v in zip(cursor.description, tuple(row)) if c[0] != "computed_at"}


def test_windowed_result_equals_full_computation(served):
    app, client, db, today = served
    days = [today - timedelta(days=i) for i in range(1, 4)]
    full = {d: health(db, d) for d in days}
    old = health(db, today - timedelta(days=20))
    stamp = db.execute("SELECT computed_at FROM derived_daily_health WHERE date_local=?",
                       ((today - timedelta(days=20)).isoformat(),)).fetchone()[0]
    with db:
        db.execute("UPDATE derived_daily_health SET sleep_s=1, hrv_sdnn_ms=1 WHERE date_local>=?", (days[-1].isoformat(),))
    got = recent.refresh_recent(app.state.database.path, days, today)
    assert got["days"] == 3 and got["samples"] < len(history(today))
    assert {d: health(db, d) for d in days} == full
    assert health(db, today - timedelta(days=20)) == old
    assert db.execute("SELECT computed_at FROM derived_daily_health WHERE date_local=?",
                      ((today - timedelta(days=20)).isoformat(),)).fetchone()[0] == stamp


def score(db, day):
    row = db.execute("SELECT value FROM derived_scores_v2 WHERE date_local=? AND score='sleep'", (day.isoformat(),)).fetchone()
    return None if row is None else row[0]


def test_a_sleep_batch_updates_the_score_after_the_shared_window(served):
    app, client, db, today = served
    worker = app.state.energy_worker
    assert score(db, today) is None
    before = time.time()
    response, _, _ = post(client, [night(9001, today, 7.5)])
    assert response.status_code == 200 and response.json()["committed"] is True
    due, = db.execute("SELECT available_at FROM health_refresh_jobs WHERE date_local=?", (today.isoformat(),)).fetchone()
    energy_due, = db.execute("SELECT min(available_at) FROM energy_refresh_jobs").fetchone()
    assert due == pytest.approx(energy_due, abs=1) and due >= before + worker.coalesce_seconds - 1
    assert worker.run_followup(now=due - 1) is False and score(db, today) is None
    assert worker.run_followup(now=due + 1) is True
    assert score(db, today) is not None
    assert db.execute("SELECT count(*) FROM health_refresh_jobs").fetchone()[0] == 0
    assert db.execute("SELECT count(*) FROM derived_alerts WHERE date_local=?", (today.isoformat(),)).fetchone()[0] == 1
    assert client.get("/api/sleep/bedtime", headers={"Authorization": "Bearer fixture"}).json()["nights_used"] == 7


def test_followup_is_not_reentrant_and_keeps_a_newer_upload(served):
    app, client, db, today = served
    path, worker = app.state.database.path, app.state.energy_worker
    with db:
        H.enqueue(db, [today], 0, now=100)
    calls = []

    def compute(db_path, dates, day):
        assert worker.run_followup(now=200) is False            # same file lock: no second run
        if not calls:
            with sqlite3.connect(path) as other:
                H.enqueue(other, [today], 0, now=150)           # arrives while computing
        calls.append(dates)

    worker.followup = lambda db_path, now=None: H.run_due(db_path, now, compute)
    assert worker.run_followup(now=120) is True
    assert db.execute("SELECT count(*) FROM health_refresh_jobs").fetchone()[0] == 1
    assert worker.run_followup(now=200) is True and len(calls) == 2
    assert db.execute("SELECT count(*) FROM health_refresh_jobs").fetchone()[0] == 0


def test_failures_never_touch_the_ack_and_are_retried_a_few_times(served, monkeypatch):
    app, client, db, today = served
    worker = app.state.energy_worker
    monkeypatch.setattr(H, "enqueue", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("journal broke")))
    response, _, _ = post(client, [night(9002, today)])
    assert response.status_code == 200 and response.json()["committed"] is True
    assert db.execute("SELECT count(*) FROM energy_refresh_jobs").fetchone()[0] > 0       # energy journal kept
    monkeypatch.undo()
    start = time.time() + 3600                                    # past any pending energy deadline
    with db:
        H.enqueue(db, [today], 0, now=start)

    def broken(*_):
        raise RuntimeError("compute broke")

    worker.followup = lambda db_path, now=None: H.run_due(db_path, now, broken)
    now = start
    for attempt in range(H.MAX_ATTEMPTS):
        now += 10_000
        assert worker.run_followup(now=now) is False
    assert tuple(db.execute("SELECT attempts, last_error FROM health_refresh_jobs").fetchone()) == (H.MAX_ATTEMPTS, "RuntimeError")
    assert H.run_due(app.state.database.path, now + 10**6, broken) is False


def test_which_dates_are_queued():
    today = date(2026, 3, 31)
    assert H.affected_dates(night(1, today), today) == {today}
    assert H.affected_dates(sample(2, H.HK_HRV, at(today, 3), value=50.0), today) == {today}
    assert H.affected_dates(sample(3, H.HK_RHR, at(today - timedelta(days=30), 6), value=50.0), today) == set()
    assert H.affected_dates(sample(4, l2.HK_HR, at(today, 3), value=50.0), today) == set()
    assert H.affected_dates({"typeID": H.HK_RHR, "start": None}, today) == set()


def test_the_worker_thread_runs_the_followup(served):
    app, client, db, today = served
    worker = app.state.energy_worker
    done = threading.Event()
    worker.followup = lambda db_path, now=None: done.set() or False
    worker.start()
    try:
        assert done.wait(5)
    finally:
        worker.stop()


def test_daily_compute_cli_carries_load_and_reports_value_free(served, monkeypatch, capsys):
    app, client, db, today = served
    with db:
        db.execute("DELETE FROM derived_daily_load")
        db.execute("INSERT INTO derived_daily_load(date_local,sessions,sessions_with_load,trimp,ctl,atl,tsb,algorithm_version,"
                   "params_hash,computed_at) VALUES (?,1,1,50,40,50,-10,'x','x','x')", ((today - timedelta(days=2)).isoformat(),))
    monkeypatch.setattr("sys.argv", ["daily_compute", "--db", str(app.state.database.path)])
    assert daily_compute.main() == 0
    assert capsys.readouterr().out.startswith("daily_compute=ok days=")
    newest = db.execute("SELECT date_local, trimp FROM derived_daily_load ORDER BY date_local DESC LIMIT 1").fetchone()
    assert tuple(newest) == (today.isoformat(), 0)
    ctl, = db.execute("SELECT ctl FROM derived_daily_load WHERE date_local=?", (today.isoformat(),)).fetchone()
    assert ctl == pytest.approx(40 * math.exp(-2 / 42))


def test_uploads_are_acknowledged_while_the_long_read_runs(served, monkeypatch):
    app, client, db, today = served
    real, seen = l2.build_daily, []

    def during(connection, *args):
        response, _, _ = post(client, [night(9100, today)])
        seen.append(response.status_code)
        return real(connection, *args)

    monkeypatch.setattr(l2, "build_daily", during)
    started = time.monotonic()
    recent.refresh_recent(app.state.database.path, [today - timedelta(days=1)], today)
    assert seen == [200] and time.monotonic() - started < 5      # no wait on a write lock

import sqlite3
import sys
from datetime import date

import pytest

from app.cli import alert_push, bedtime_push, daily_compute, refresh_extras, retry, weekly_review

LOCK = sqlite3.OperationalError("database is locked")


class Clock:
    def __init__(self, monkeypatch, on_sleep=None):
        self.now, self.waits, self.on_sleep = 0.0, [], on_sleep
        monkeypatch.setattr(retry.time, "monotonic", lambda: self.now)
        monkeypatch.setattr(retry.time, "sleep", self.sleep)

    def sleep(self, seconds):
        self.waits.append(seconds)
        self.now += seconds
        if self.on_sleep:
            self.on_sleep()


def flaky(failures, result="done", error=LOCK):
    calls = []

    def step(*args, **kwargs):
        calls.append(1)
        if len(calls) <= failures:
            raise error
        return result
    return step, calls


def test_waits_grow_and_stay_inside_ten_minutes(monkeypatch):
    clock = Clock(monkeypatch)
    step, calls = flaky(3)
    assert retry.retry_locked(step) == "done" and clock.waits == [30, 60, 120] and len(calls) == 4
    clock = Clock(monkeypatch)
    step, calls = flaky(99)
    with pytest.raises(sqlite3.OperationalError):
        retry.retry_locked(step)
    assert clock.waits == [30, 60, 120, 120, 120, 120] and sum(clock.waits) <= 600 and len(calls) == 7
    clock = Clock(monkeypatch)
    clock.now = 100.0
    with pytest.raises(sqlite3.OperationalError):
        retry.retry_locked(flaky(99)[0], until=250.0)                 # a shared budget that is nearly used up
    assert clock.waits == [30, 60]


def test_other_errors_are_not_retried(monkeypatch):
    clock = Clock(monkeypatch)
    step, calls = flaky(1, error=sqlite3.OperationalError("no such table: x"))
    with pytest.raises(sqlite3.OperationalError):
        retry.retry_locked(step)
    assert clock.waits == [] and len(calls) == 1


def test_a_real_lock_is_waited_out_and_rolled_back(tmp_path, monkeypatch):
    path = tmp_path / "l.sqlite3"
    holder = sqlite3.connect(path, isolation_level=None)
    holder.execute("PRAGMA journal_mode=WAL")
    holder.execute("CREATE TABLE t(x)")
    holder.execute("BEGIN IMMEDIATE")
    clock = Clock(monkeypatch, on_sleep=lambda: holder.in_transaction and holder.execute("COMMIT"))
    writer = sqlite3.connect(path, timeout=0.05)

    def step():
        with writer:
            writer.execute("INSERT INTO t VALUES (1)")
    retry.retry_locked(step, connection=writer)
    assert clock.waits == [30] and writer.execute("SELECT count(*) FROM t").fetchone()[0] == 1


def run_main(monkeypatch, module, *args):
    monkeypatch.setattr(sys, "argv", ["job", *args])
    return module.main()


def test_daily_compute_retries(tmp_path, monkeypatch, capsys):
    Clock(monkeypatch)
    (tmp_path / "db").touch()
    step, calls = flaky(2, {"days": 3})
    monkeypatch.setattr(daily_compute, "refresh_recent", step)
    assert run_main(monkeypatch, daily_compute, "--db", str(tmp_path / "db")) == 0 and len(calls) == 3
    monkeypatch.setattr(daily_compute, "refresh_recent", flaky(99)[0])
    assert run_main(monkeypatch, daily_compute, "--db", str(tmp_path / "db")) == 1
    assert "daily_compute=failed:OperationalError" in capsys.readouterr().out


def test_refresh_extras_retries_each_step(monkeypatch):
    clock = Clock(monkeypatch)
    step, calls = flaky(1)
    monkeypatch.setattr(refresh_extras.alerts, "build_alerts", step)
    monkeypatch.setattr(refresh_extras.power_curve, "build_power_bests", flaky(0)[0])
    monkeypatch.setattr(refresh_extras.weekly_review, "build_review", flaky(99)[0])
    monkeypatch.setattr(refresh_extras.training_plan, "save_drafts", flaky(0)[0])
    result = refresh_extras.refresh(sqlite3.connect(":memory:"), date(2026, 11, 25))
    assert result == {"alerts": "ok", "power_bests": "ok", "weekly_review": "failed:OperationalError", "training_drafts": "ok"}
    assert len(calls) == 2 and sum(clock.waits) <= 600


@pytest.mark.parametrize("module", [alert_push, weekly_review])
def test_report_pushes_retry(tmp_path, monkeypatch, capsys, module):
    Clock(monkeypatch)
    step, calls = flaky(2, "message text")
    monkeypatch.setattr(module, "run", step)
    run_main(monkeypatch, module, "--db", str(tmp_path / "db"))
    assert len(calls) == 3 and capsys.readouterr().out == "message text\n"


def test_bedtime_push_retries(tmp_path, monkeypatch, capsys):
    Clock(monkeypatch)
    (tmp_path / "db").touch()
    step, calls = flaky(2, "bed")
    monkeypatch.setattr(bedtime_push, "pending_push", step)
    run_main(monkeypatch, bedtime_push, "--db", str(tmp_path / "db"))
    assert len(calls) == 3 and capsys.readouterr().out == "bed\n"

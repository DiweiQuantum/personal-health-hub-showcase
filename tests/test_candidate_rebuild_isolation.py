from datetime import date, timedelta
import json

from app.db import Database
from app.hubanalytics import durability, hk_workouts, jobs, l2


def test_daily_calibration_is_as_of_and_unknown_load_invalidates_trend(tmp_path):
    db = Database(tmp_path / 'daily.sqlite3')
    db.initialize()
    c = db.connection
    l2.ensure_tables(c, legacy=False)
    start = date(2026, 1, 1)
    days = [str(start + timedelta(days=i)) for i in range(5)]
    rows = [(days[1], 'ride', i * 2, i, 100) for i in range(1, 31)]
    rows += [(days[0], 'run', None, 20, 0), (days[2], 'run', None, 20, 0), (days[3], 'walk', None, None, 0)]
    l2.build_candidate_daily(c, start + timedelta(days=4), 'offline', extra_rows=rows)
    got = c.execute('SELECT ctl_42, load_by_sport_json FROM derived_daily_load_candidate ORDER BY date_local').fetchall()
    assert json.loads(got[0][1])['run']['tss_points'] is None
    assert json.loads(got[2][1])['run']['tss_points'] == 40
    assert [r[0] is not None for r in got] == [False, False, True, False, False]
    db.close()


def test_candidate_gate_healthkit_coverage_and_ddl_rollback(tmp_path, monkeypatch):
    db = Database(tmp_path / 'isolation.sqlite3')
    db.initialize()
    c = db.connection
    jobs.ensure_tables(c)
    today = date(2026, 1, 1)
    params = {'hr_rest': 55, 'hr_max': 195, 'k': 1.92}
    monkeypatch.setattr(hk_workouts, 'healthkit_extra_sessions', lambda *_: [
        {'date_local': str(today), 'activity_type': 'hk_37', 'duration_s': 900, 'average_hr_bpm': 150},
    ])
    legacy = l2.compute_l2(c, params, today)
    existing = lambda: c.execute("SELECT COUNT(*) FROM sqlite_master WHERE name LIKE 'derived_%_candidate'").fetchone()[0]
    assert existing() == 0
    original = durability.rebuild_durability

    def fail(*_):
        raise RuntimeError('synthetic failure')

    monkeypatch.setattr(durability, 'rebuild_durability', fail)
    failed = l2.compute_l2(c, params, today, enable_candidates=True)
    assert failed['candidate_error'] == 'RuntimeError'
    assert failed['daily'] == legacy['daily']
    assert existing() == 0
    monkeypatch.setattr(durability, 'rebuild_durability', original)
    ok = l2.compute_l2(c, params, today, enable_candidates=True)
    assert ok['candidate_load']['healthkit_only_sessions'] == 1
    sports = json.loads(c.execute('SELECT load_by_sport_json FROM derived_daily_load_candidate').fetchone()[0])
    assert sports['run']['sessions'] == 1 and sports['run']['trimp_points'] > 0
    assert sports['run']['tss_points'] is None
    db.close()

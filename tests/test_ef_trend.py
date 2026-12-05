import json
import sqlite3

import pytest

from app.hubanalytics.ef_trend import build_ef_trend
from app.hubanalytics.l2 import DDL


@pytest.fixture
def db():
    conn = sqlite3.connect(':memory:')
    conn.executescript(DDL + '''
        CREATE TABLE derived_runs (id INTEGER PRIMARY KEY, job TEXT, params_json TEXT);
    ''')
    conn.execute('INSERT INTO derived_runs(job, params_json) VALUES (?, ?)',
                 ('l2', json.dumps({'session': {'hr_max': 200}})))
    return conn


def ride(db, **overrides):
    values = dict(date_local='2026-11-24', sport='ride', activity_type='Ride', stream_source='Garmin',
                  duration_s=3600, hr_s=3600, avg_hr_stream=140, power_s=3600,
                  avg_power_w=200, np_w=200, efficiency_factor=1.4, ef_basis='np_per_hr',
                  decoupling_pct=0, flags_json='[]', input_fingerprint='x', algorithm_version='x',
                  params_hash='x', computed_at='x')
    values.update(overrides)
    db.execute('INSERT INTO derived_session_features (' + ','.join(values) + ') VALUES (' +
               ','.join('?' for _ in values) + ')', tuple(values.values()))


def point(db, day='2026-11-24'):
    return build_ef_trend(db, [day])['series'][0]['points'][0]


def test_window_median_denominator_and_contexts(db):
    ride(db, date_local='2026-10-28', efficiency_factor=1.0)
    ride(db, date_local='2026-11-24', efficiency_factor=2.0)
    ride(db, date_local='2026-11-23', np_w=230)  # intervals
    ride(db, date_local='2026-10-27', efficiency_factor=9.0)  # outside window
    ride(db, sport='run')
    ride(db, activity_type='VirtualRide', efficiency_factor=3.0)
    ride(db, stream_source='intervals_icu', efficiency_factor=4.0)
    ride(db, stream_source=None)
    before = db.total_changes
    result = build_ef_trend(db, ['2026-11-24', '2026-12-23'])
    assert db.total_changes == before
    assert result['status'] == 'ok' and result['hr_max_basis'] == 'l2.session.hr_max'
    assert len(result['series']) == 3
    series = next(s for s in result['series'] if (s['activity_type'], s['stream_source']) == ('ride', 'garmin'))
    assert series['points'][0] == dict(date='2026-11-24', median_ef=1.5, n=2, total=3, coverage=2/3)
    assert series['points'][1] == dict(date='2026-12-23', median_ef=None, n=0, total=0, coverage=None)


@pytest.mark.parametrize('changes,accepted', [
    ({}, True), ({'duration_s': 1199}, False),
    ({'duration_s': 1200, 'hr_s': 960, 'power_s': 1320, 'avg_hr_stream': 120, 'np_w': 190}, True),
    ({'avg_hr_stream': 170, 'np_w': 210}, True),
    ({'avg_hr_stream': 119.99}, False), ({'avg_hr_stream': 170.01}, False),
    ({'hr_s': 2879}, False), ({'power_s': 3961}, False),
    ({'np_w': 189.9}, False), ({'np_w': 210.1}, False),
    ({'decoupling_pct': -5}, True), ({'decoupling_pct': 5}, True),
    ({'decoupling_pct': -5.01}, False), ({'decoupling_pct': 5.01}, False),
    ({'decoupling_pct': None}, True),
    ({'duration_s': 4199, 'hr_s': 4199, 'power_s': 4199, 'decoupling_pct': None}, True),
    ({'duration_s': 4200, 'hr_s': 4200, 'power_s': 4200, 'decoupling_pct': None}, False),
    ({'efficiency_factor': 0}, False), ({'np_w': float('inf')}, False),
    ({'avg_power_w': 0}, False), ({'ef_basis': 'other'}, False),
])
def test_eligibility(db, changes, accepted):
    ride(db, **changes)
    p = point(db)
    assert (p['n'], p['total'], p['coverage']) == (int(accepted), 1, float(accepted))


def test_unavailable_missing_and_empty(db):
    assert build_ef_trend(sqlite3.connect(':memory:'), [])['status'] == 'l2_unavailable'
    assert build_ef_trend(db, ['2026-11-24'])['series'] == []
    db.execute("INSERT INTO derived_runs(job, params_json) VALUES ('l2', '{}')")
    assert build_ef_trend(db, ['2026-11-24'])['status'] == 'hr_max_missing'
    db.execute("DELETE FROM derived_runs")
    assert build_ef_trend(db, [])['status'] == 'l2_unavailable'

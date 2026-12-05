"""Synthetic checks for the private read-only P0 audit; uses the PHH conftest guard."""
import importlib.util
import json
import sqlite3
from contextlib import closing
from datetime import date, timedelta
from pathlib import Path
from statistics import stdev

import pytest

spec = importlib.util.spec_from_file_location(
    "training_load_audit", Path(__file__).resolve().parents[1] / "scripts/training_load_audit.py")
assert spec and spec.loader
A = importlib.util.module_from_spec(spec)
spec.loader.exec_module(A)
DAY = date(2026, 1, 31)
ONE = timedelta(days=1)
APPLE = "healthkit:com.apple.health.synthetic"


def health(**values) -> dict[str, str | int]:
    return dict(values, sources_json=json.dumps({k: APPLE for k in values}))


def test_sqlite_uri_is_readonly_even_with_special_characters(tmp_path):
    db = tmp_path / 'test snapshot#?.sqlite'
    with closing(sqlite3.connect(db)) as con, con:
        con.execute('CREATE TABLE synthetic(value)')
        con.execute('INSERT INTO synthetic VALUES (7)')
    initial = db.read_bytes()
    with closing(A.snapshot(db)) as read:
        assert read.execute('PRAGMA query_only').fetchone() == (1,)
        assert read.execute('SELECT value FROM synthetic').fetchone() == (7,)
        with pytest.raises(sqlite3.OperationalError, match='readonly'):
            read.execute('DELETE FROM synthetic')
        read.execute('PRAGMA query_only = OFF')
        with pytest.raises(sqlite3.OperationalError, match='readonly'):
            read.execute('DELETE FROM synthetic')
    assert db.read_bytes() == initial


def test_hrv_uses_disjoint_dates_exact_source_and_sample_sd():
    rows = {DAY - i * ONE: health(hrv_sdnn_ms=35 + i) for i in range(35)}
    rows[DAY - 3 * ONE]['sources_json'] = '{"hrv_sdnn_ms":"healthkit:com.apple.health.other"}'
    rows[DAY - 34 * ONE]['sources_json'] = '{"hrv_sdnn_ms":"healthkit:other"}'
    assert A.hrv_windows(DAY, rows) == pytest.approx((38.0, 6, 55.0, 27, .5 * stdev(range(42, 69))))
    assert A.hrv_windows(DAY, {DAY: rows[DAY]}) == (None, 1, None, 0, None)


def test_power_with_ftp_wins_and_grid_is_capped():
    grids = {'power': {0: 0, 1: 55, 2: 75, 3: 150}, 'hr': {0: 110, 1: 120}}
    assert A.session_intensity(2, grids, 100, 200) == ('power', [.5, .5, .5, 0, 0, 0, .5], 0)
    assert A.session_intensity(3, grids, None, 200) == ('hr', [0, 1, 1, 0, 0, 0], 1)
    assert A.session_intensity(3, grids, None, None) == (None, [], 3)


def test_strict_streak_broken_by_equal_threshold_and_missing_days():
    ds = A.dates(DAY - 5 * ONE, DAY)
    loads = {d: {'tsb': v} for d, v in zip(ds, (12, 11, 10, 11, None, 12))}
    assert A.streaks(ds, loads, 10) == [ds[:2], ds[3:4], ds[-1:]]


def test_proxy_excludes_other_sources_rides_and_suspects_without_mutation():
    rows = {DAY - i * ONE: health(resting_hr=60) for i in range(29)}
    rows[DAY]['resting_hr'] = 95
    rows[DAY - ONE]['resting_hr'] = 110  # ride
    rows[DAY - 2 * ONE]['resting_hr'] = 100  # flagged
    rows[DAY - 3 * ONE]['sources_json'] = '{"resting_hr":"healthkit:com.apple.health.another"}'
    without, proxy, references = A.rhr_sensitive(rows, {DAY, DAY - 2 * ONE}, {DAY - ONE})
    assert references[DAY] == (60, 25)
    assert rows[DAY]['resting_hr'] == 95
    assert without[DAY]['resting_hr'] is None
    assert proxy[DAY]['resting_hr'] == 60
    assert proxy[DAY - ONE]['resting_hr'] == 110


def test_in_memory_v2_crosscheck_fails_closed_on_disagreement():
    rows = {DAY: dict.fromkeys(A.scores.HEALTH_COLUMNS)}
    rows[DAY]['date_local'] = DAY.isoformat()
    expected: dict[tuple[date, str], int | None] = {(DAY, 'recovery'): None, (DAY, 'sleep'): None}
    assert A.verify_rebuild(DAY, 1, rows, expected) == 2
    expected[DAY, 'recovery'] = 1
    with pytest.raises(ValueError, match='mismatch'):
        A.verify_rebuild(DAY, 1, rows, expected)

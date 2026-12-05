import csv
import json
import math
import sqlite3
import stat
import subprocess
import sys
from datetime import date, timedelta
from pathlib import Path
from statistics import stdev

import pytest
from app.hubanalytics import scores as S

D = date(2026, 1, 31)

def data():
    return {D-timedelta(days=i): {"hrv_sdnn_ms": 50+i % 5, "resting_hr": 55, "sources_json": json.dumps({"hrv_sdnn_ms": "healthkit:com.apple.health.watch"})} for i in range(70)}

def hrv(rows):
    return next((c for c in S.recovery(D, rows, [], v2=True)["components"] if c["name"] == "hrv"), None)

def test_window_and_log_cv(monkeypatch):
    rows = data()
    c = hrv(rows)
    assert c is not None
    logs = [math.log(rows[D-timedelta(days=i)]["hrv_sdnn_ms"]) for i in range(7)]
    assert c["window_count"] == 7 and c["baseline_count"] == 28
    assert c["value"] == round(math.exp(sum(logs)/7), 1)
    assert c["hrv_cv7"] == pytest.approx(100*stdev(logs)/(sum(logs)/7))
    assert "weight" in c and "hrv_cv7" not in S.RECOVERY_WEIGHTS
    result = S.recovery(D, rows, [], v2=True)
    cv = next(c for c in result['components'] if c['name'] == 'hrv_cv7')
    assert cv['value'] == c['hrv_cv7'] and cv['display_only'] is True
    assert {'weight', 'points', 'sub_score'}.isdisjoint(cv)
    monkeypatch.setattr(S, 'stdev', lambda logs: 0)
    altered = S.recovery(D, rows, [], v2=True)
    assert next(c for c in altered['components'] if c['name'] == 'hrv_cv7')['value'] == 0
    assert (altered['value'], altered['coverage'], altered['missing']) == (result['value'], result['coverage'], result['missing'])
    rows[D]["hrv_sdnn_ms"] = 0
    c = hrv(rows)
    assert c["window_end"] == (D-timedelta(days=1)).isoformat()
    rows[D-timedelta(days=1)]["hrv_sdnn_ms"] = None
    assert hrv(rows) is None

def test_thresholds_and_nonoverlap():
    rows = data()
    for i in range(4, 7): rows[D-timedelta(days=i)]["hrv_sdnn_ms"] = None
    assert hrv(rows)["window_count"] == 4
    rows[D-timedelta(days=3)]["hrv_sdnn_ms"] = None
    assert hrv(rows) is None
    rows = data()
    for i in range(21, 35): rows[D-timedelta(days=i)]["hrv_sdnn_ms"] = None
    assert hrv(rows)["baseline_count"] == 14
    rows[D-timedelta(days=20)]["hrv_sdnn_ms"] = None
    assert hrv(rows) is None
    result = S.recovery(D, rows, [], v2=True)
    assert result['value'] is None and result['reason'] == 'baseline_insufficient'
    assert next(c for c in result['components'] if c['name'] == 'hrv_cv7')['window_count'] == 7

def test_preservation_transaction_and_reader():
    con = sqlite3.connect(":memory:")
    con.execute("CREATE TABLE derived_daily_health(date_local TEXT, hrv_sdnn_ms REAL, resting_hr REAL, sources_json TEXT)")
    con.executemany("INSERT INTO derived_daily_health VALUES (?,?,?,?)", [(d.isoformat(), r['hrv_sdnn_ms'], r['resting_hr'], r['sources_json']) for d,r in data().items()])
    con.execute(S.DDL)
    legacy = (D.isoformat(), 'recovery', 99, 1, '[]', '[]', None, 'v1', 'custom_unvalidated', 'then')
    con.execute('INSERT INTO derived_scores VALUES (?,?,?,?,?,?,?,?,?,?)', legacy)
    con.commit()
    con.execute('BEGIN')
    S.build_scores(con, D, 'now', days=3)
    assert con.execute('SELECT * FROM derived_scores').fetchall() == [legacy]
    S.build_scores(con, D, 'now', days=3)
    assert con.execute('SELECT count(*) FROM derived_scores_v2').fetchone()[0] == 9
    con.execute("UPDATE derived_scores_v2 SET value=NULL WHERE date_local=? AND score='recovery'", (D.isoformat(),))
    picked = [r for r in S.read_score_rows(con, D.isoformat()) if r[1] == 'recovery']
    assert len(picked) == 1 and picked[0][2] is None and picked[0][7] == S.SCORES_ALGORITHM
    con.execute('ROLLBACK')
    assert not con.execute("SELECT name FROM sqlite_master WHERE name='derived_scores_v2'").fetchone()
    assert S.read_score_rows(con, D.isoformat())[0][2] == 99

def test_future_rows_not_deleted_and_missing_versions():
    con = sqlite3.connect(':memory:')
    con.execute('CREATE TABLE derived_daily_health(date_local TEXT, hrv_sdnn_ms REAL, resting_hr REAL, sources_json TEXT)')
    con.executemany('INSERT INTO derived_daily_health VALUES (?,?,?,?)', [(d.isoformat(), r['hrv_sdnn_ms'], r['resting_hr'], r['sources_json']) for d,r in data().items()])
    assert S.read_score_rows(con, '2000-01-01') == []
    S.build_scores(con, D, 'now', days=1)
    future = (D+timedelta(days=1)).isoformat()
    con.execute("INSERT INTO derived_scores_v2 VALUES (?, 'sleep', 10, 1, '[]', '[]', NULL, 'v2', 'e', 'x')", (future,))
    S.build_scores(con, D, 'later', days=1)
    assert con.execute('SELECT value FROM derived_scores_v2 WHERE date_local=?', (future,)).fetchone()[0] == 10


def test_report_synthetic_no_gap_bridging():
    import importlib.util
    from pathlib import Path
    spec = importlib.util.spec_from_file_location('score_report', Path(__file__).resolve().parents[1] / 'scripts/compare_scores_v1_v2.py')
    report = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(report)
    rows = data()
    del rows[D-timedelta(days=2)]
    csv_rows = []
    result = report.compare(rows, D, 5, csv_rows=csv_rows)
    assert result['recovery_pairs'] == 4
    assert result['consecutive_pairs'] == 2
    assert result['sleep_equal'] and result['load_equal']
    assert len(csv_rows) == 5
    assert csv_rows[2]['date_local'] == (D - timedelta(days=2)).isoformat()
    assert csv_rows[2]['v2_recovery_reason'] == 'no_daily_health'
    assert 'v2_recovery' not in csv_rows[2]


def test_report_reads_offline_copy_and_compares_writer(tmp_path):
    db = tmp_path / 'offline # comparison?.sqlite'
    with sqlite3.connect(db) as con:
        con.execute('CREATE TABLE derived_daily_health(date_local TEXT, hrv_sdnn_ms REAL, resting_hr REAL, sources_json TEXT, sleep_s REAL, trimp REAL)')
        rows = data()
        rows.update({D-timedelta(days=i): {**rows[D-timedelta(days=i % 70)]} for i in range(70, 100)})
        con.executemany('INSERT INTO derived_daily_health VALUES (?,?,?,?,?,?)', [
            (d.isoformat(), r['hrv_sdnn_ms'], r['resting_hr'], r['sources_json'], 27000, 50) for d,r in rows.items()])
    original = db.read_bytes()
    cli = Path(__file__).resolve().parents[1] / 'scripts/compare_scores_v1_v2.py'
    output = tmp_path / 'scores.csv'
    command = [sys.executable, str(cli), str(db), '--end', D.isoformat()]
    result = json.loads(subprocess.check_output([*command, '--csv', str(output)], text=True))
    assert db.read_bytes() == original
    assert result['compared_days'] == result['recovery_pairs'] == 60
    assert result['consecutive_pairs'] == 59
    assert result['sleep_load_mismatches'] == {'sleep': 0, 'load': 0}
    assert result['sleep_equal'] and result['load_equal']
    with output.open(newline='') as source:
        records = list(csv.DictReader(source))
    assert stat.S_IMODE(output.stat().st_mode) == 0o600
    assert [row['date_local'] for row in records] == [(D - timedelta(days=i)).isoformat() for i in range(59, -1, -1)]
    assert all(row['v1_sleep'] == row['v2_sleep'] and row['v1_load'] == row['v2_load'] for row in records)
    assert all(row['v1_recovery'] and row['v2_recovery'] for row in records)
    refused = subprocess.run([*command, '--csv', str(db)], capture_output=True, text=True)
    assert refused.returncode != 0 and 'must not be the input' in refused.stderr
    assert db.read_bytes() == original


def test_mixed_v1_v2_across_api_and_tool(tmp_path):
    from fastapi.testclient import TestClient
    from app.main import create_app
    from app.knowledge.tools import ToolContext, get_scores

    app = create_app(tmp_path/'mix.sqlite', read_token='test')
    client = TestClient(app)
    con = app.state.database.connection
    today = date.today()
    day = today.isoformat()
    con.execute(S.DDL)
    con.executemany('INSERT INTO derived_scores VALUES (?,?,?,?,?,?,?,?,?,?)', [
        (day, metric, 60, 1, '[]', '[]', None, 'daily-scores-v1', S.EVIDENCE, 'then')
        for metric in ('recovery', 'sleep')])
    con.commit()
    fetch = lambda: client.get('/api/analytics/scores?days=1', headers={'Authorization': 'Bearer test'}).json()['items'][0]
    tool = lambda: get_scores(con, {'days': 1}, ToolContext(today=today, run_id=0))
    assert fetch()['recovery']['value'] == 60
    assert tool()['algorithm'] == 'daily-scores-v1'
    con.execute(S.DDL.replace('derived_scores(', 'derived_scores_v2('))
    cv = {'name': 'hrv_cv7', 'value': 5, 'display_only': True}
    con.execute('INSERT INTO derived_scores_v2 VALUES (?,?,?,?,?,?,?,?,?,?)',
                (day, 'recovery', None, 0, json.dumps([cv]), '["hrv"]', 'baseline_insufficient', S.SCORES_ALGORITHM, S.EVIDENCE, 'now'))
    con.commit()
    mixed = fetch()
    assert mixed['recovery']['value'] is None and mixed['recovery']['algorithm_version'] == S.SCORES_ALGORITHM
    assert mixed['recovery']['components'] == [cv]
    assert mixed['sleep']['value'] == 60 and mixed['sleep']['algorithm_version'] == 'daily-scores-v1'
    report = tool()
    assert report['algorithm'] == 'mixed'
    assert report['days'][0]['recovery']['algorithm_version'] == S.SCORES_ALGORITHM
    assert report['days'][0]['recovery']['components'] == [cv]
    assert report['days'][0]['sleep']['algorithm_version'] == 'daily-scores-v1'


def test_failed_rebuild_preserves_previous_rows():
    con = sqlite3.connect(':memory:')
    con.execute('CREATE TABLE derived_daily_health(date_local TEXT, sleep_s REAL, trimp REAL)')
    con.execute('INSERT INTO derived_daily_health VALUES (?, 27000, 50)', (D.isoformat(),))
    con.commit()
    S.build_scores(con, D, 'old', days=1)
    before = con.execute('SELECT * FROM derived_scores_v2').fetchall()
    con.execute("CREATE TRIGGER fail_load BEFORE INSERT ON derived_scores_v2 WHEN NEW.score = 'load' BEGIN SELECT RAISE(ABORT, 'fixture failure'); END")
    with pytest.raises(sqlite3.IntegrityError, match='fixture failure'):
        S.build_scores(con, D, 'new', days=1)
    assert con.execute('SELECT * FROM derived_scores_v2').fetchall() == before


def test_non_apple_sources_are_excluded():
    rows = data()
    rows[D]["sources_json"] = json.dumps({"hrv_sdnn_ms": "healthkit:com.garmin.app"})
    assert hrv(rows)["window_end"] == (D-timedelta(days=1)).isoformat()
    rows[D-timedelta(days=1)]["sources_json"] = "{}"
    assert hrv(rows) is None
    rows = data()
    for i in range(7, 22):
        rows[D-timedelta(days=i)]["sources_json"] = "{}"
    assert hrv(rows) is None

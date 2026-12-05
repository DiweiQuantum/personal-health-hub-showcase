"""FTP estimates (2026-11-22)."""
import json
from datetime import date

import pytest

from app.db import Database
from app.hubanalytics.l2 import ensure_tables
from app.hubanalytics.power import ftp_estimates

TODAY = date(2026, 11, 22)


@pytest.fixture
def con(tmp_path):
    db = Database(tmp_path / "hub.sqlite3"); db.initialize()
    ensure_tables(db.connection)
    yield db.connection
    db.close()


def add(con, aid, day, mmp):
    con.execute("INSERT INTO derived_session_features(activity_id, date_local, sport, hr_s, power_s, mmp_json, flags_json,"
                " input_fingerprint, algorithm_version, params_hash, computed_at) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                (aid, day, "ride", 0, 0, json.dumps(mmp), "[]", "f", "v", "h", "t"))


def test_estimates_by_window_and_reference(con):
    add(con, 1, "2026-11-20", {"5": 800, "60": 400, "300": 300, "1200": 250})
    add(con, 2, "2026-09-01", {"300": 320, "1200": 270})                        # only in the 90-day window
    con.execute("CREATE TABLE intervals_activity_reference(source_record_id TEXT, source_revision TEXT, date_local TEXT,"
                " activity_type TEXT, training_load REAL, intensity REAL, ftp REAL, eftp REAL, trimp REAL, np_w REAL, fetched_at TEXT)")
    con.execute("INSERT INTO intervals_activity_reference VALUES ('i1','r','2026-11-21','Ride',1,1,269,245,1,1,'t')")
    con.execute("INSERT INTO athlete_settings_history(setting_name, value_json, unit, effective_from, source_system)"
                " VALUES ('intervals_ftp_w','269.0','W','2026-11-22','intervals_icu')")
    out = ftp_estimates(con, TODAY)
    w42 = out["windows"]["last_42_days"]
    assert w42["ftp_20min_95_w"] == round(0.95 * 250)
    assert w42["cp_2param_w"] == round((250 * 1200 - 300 * 300) / 900)          # 233
    assert w42["w_prime_kj"] == pytest.approx(round((300 - (250 * 1200 - 300 * 300) / 900) * 0.3, 1))
    w90 = out["windows"]["last_90_days"]
    assert w90["best_20min_w"] == {"watts": 270, "date": "2026-09-01"} and w90["cp_2param_w"] == round((270 * 1200 - 320 * 300) / 900)
    ref = out["reference"]
    assert ref["intervals_eftp_latest_w"] == {"watts": 245, "date": "2026-11-21"}
    assert ref["intervals_ftp_setting_w"]["watts"] == 269 and "hub_ftp_setting_w" not in ref


def test_no_power_no_estimate(con):
    out = ftp_estimates(con, TODAY)
    assert out["windows"]["last_42_days"] == {"days": 42} and out["reference"] == {}

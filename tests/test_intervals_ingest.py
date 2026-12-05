"""intervals.icu sync (2026-11-22). Fake client; no network."""
import json
import os
from datetime import date
from pathlib import Path

import pytest

from app import intervals as intervals_mod
from app.db import Database
from app.intervals import IntervalsError
from app.intervals_ingest import NotConfigured, load_key, main, run
from app.raw_archive import RawArchive
from app.reconcile import reconcile_new

TODAY = date(2026, 11, 22)


class FakeClient:
    def __init__(self, api_key, ftp=250.0):
        assert api_key == "k" * 20
        self.ftp = ftp

    def athlete(self, athlete_id):
        return {"id": "i123", "sportSettings": [{"types": ["Ride", "VirtualRide"], "ftp": self.ftp, "lthr": 165,
                                                 "max_hr": 190, "w_prime": 18000},
                                                {"types": ["Run"], "ftp": None, "lthr": 170}]}

    def wellness(self, athlete_id, oldest, newest):
        return [{"id": "2026-11-20", "restingHR": 52, "hrv": 61.0, "sleepSecs": 27000, "ctl": 70.1, "atl": 60.2,
                 "ctlLoad": 70.1, "atlLoad": 60.2, "comments": "x", "sportInfo": [{"type": "Ride"}], "locked": True},
                {"id": "2026-11-21", "restingHR": 53, "weight": None}]

    def activities(self, athlete_id, oldest, newest):
        return [{"id": "i999", "type": "Ride", "start_date": "2026-11-19T00:00:00Z", "start_date_local": "2026-11-19T08:00:00",
                 "moving_time": 3600, "elapsed_time": 3700, "distance": 30000.0, "average_heartrate": 140, "max_heartrate": 180,
                 "icu_average_watts": 180, "icu_weighted_avg_watts": 200, "icu_training_load": 65, "icu_intensity": 80.0,
                 "icu_ftp": 250, "icu_eftp": 255.5, "trimp": 90, "device_name": "Garmin Edge"}]


@pytest.fixture
def env(tmp_path: Path):
    db = Database(tmp_path / "hub.sqlite3"); db.initialize()
    db.connection.execute(
        "INSERT INTO activities(source_system, source_record_id, activity_type, start_time_utc, start_time_local, duration_s,"
        " distance_m, average_hr_bpm) VALUES ('garmin_fit','g1','road_biking','2026-11-19T00:00:00+00:00','2026-11-19 08:00:00',"
        " 3600, 30000, 140)")
    db.connection.commit()
    reconcile_new(db.connection)
    db.close()
    key = tmp_path / "intervals-icu.json"
    key.write_text(json.dumps({"api_key": "k" * 20, "athlete_id": "0"}))
    os.chmod(key, 0o600)
    return tmp_path / "hub.sqlite3", key, tmp_path


def q(db, sql, args=()):
    import sqlite3
    con = sqlite3.connect(db)
    try:
        return con.execute(sql, args).fetchall()
    finally:
        con.close()


def test_load_key_guards(tmp_path):
    with pytest.raises(NotConfigured, match="key_missing"):
        load_key(tmp_path / "none.json")
    with pytest.raises(NotConfigured, match="keychain_locked"):
        load_key(tmp_path / "none.json", keychain=lambda: (_ for _ in ()).throw(IntervalsError("keychain_unavailable")))
    assert load_key(tmp_path / "none.json", keychain=lambda: "kc") == ("kc", "0")
    bad = tmp_path / "bad.json"; bad.write_text(json.dumps({"api_key": "x"})); os.chmod(bad, 0o644)
    with pytest.raises(NotConfigured, match="unsafe_permissions"):
        load_key(bad)
    os.chmod(bad, 0o600); bad.write_text(json.dumps({"api_key": ""}))
    with pytest.raises(NotConfigured, match="incomplete"):
        load_key(bad)


def test_sync_writes_l0_l1_reference_and_settings(env):
    db, key, tmp = env
    raw = RawArchive(tmp / "raw")
    result = run(db, key, raw_archive=raw, client_factory=FakeClient, today=TODAY)
    assert result["raw_archived"] == 3 and result["activities_new"] == 1
    assert result["wellness_values"] == 4 and result["fitness_values"] == 4          # weight None, comments/locked skipped
    assert result["settings_changed"] == 4                                            # ftp, lthr, max_hr, w_prime (Ride only)
    assert q(db, "SELECT value FROM wellness_daily WHERE date_local='2026-11-20' AND metric_name='restingHR'") == [(52.0,)]
    assert q(db, "SELECT value FROM fitness_daily WHERE date_local='2026-11-20' AND metric_name='ctl'") == [(70.1,)]
    act = q(db, "SELECT duration_s, normalized_power_w, acquisition_source FROM activities WHERE source_system='intervals_icu'")
    assert act == [(3600.0, 200.0, "intervals_api")]
    assert q(db, "SELECT training_load, eftp, ftp FROM intervals_activity_reference") == [(65.0, 255.5, 250.0)]
    # reconciled into the existing Garmin session, not a second session
    groups = q(db, "SELECT COUNT(DISTINCT group_id) FROM canonical_activity_members")
    assert groups == [(1,)]
    assert q(db, "SELECT value_json FROM athlete_settings_history WHERE setting_name='intervals_ftp_w'") == [("250.0",)]
    assert q(db, "SELECT COUNT(*) FROM athlete_settings_history WHERE setting_name='ftp_w'") == [(0,)]   # never the hub's FTP
    # idempotent
    again = run(db, key, raw_archive=raw, client_factory=FakeClient, today=TODAY)
    assert again["raw_archived"] == 0 and again["activities_new"] == 0 and again["settings_changed"] == 0
    assert q(db, "SELECT COUNT(*) FROM wellness_daily WHERE source_system='intervals_icu'") == [(4,)]
    # an FTP change in intervals.icu is recorded as a new dated entry
    later = run(db, key, client_factory=lambda k: FakeClient(k, ftp=260.0), today=date(2026, 11, 25))
    assert later["settings_changed"] == 1
    assert q(db, "SELECT value_json, effective_from FROM athlete_settings_history WHERE setting_name='intervals_ftp_w'"
                 " ORDER BY effective_from") == [("250.0", "2026-11-22"), ("260.0", "2026-11-25")]


def test_window_first_run_uses_earlier_import(env):
    db, key, _ = env
    import sqlite3
    con = sqlite3.connect(db)
    con.execute("INSERT INTO provider_sync_state(provider, category, state_json) VALUES ('intervals_icu','0:complete_range',"
                "'{\"oldest\": \"2021-12-01\", \"newest\": \"2026-10-23\"}')")
    con.commit(); con.close()
    first = run(db, key, client_factory=FakeClient, today=TODAY)
    assert first["oldest"] == "2026-10-16" and first["newest"] == "2026-11-22"
    second = run(db, key, client_factory=FakeClient, today=TODAY)
    assert second["oldest"] == "2026-11-08"


def test_main_reports_not_configured_and_api_errors(env, tmp_path, monkeypatch):
    db, key, _ = env
    status = tmp_path / "status.json"
    monkeypatch.setattr(intervals_mod.IntervalsClient, "key_from_keychain",
                        staticmethod(lambda: (_ for _ in ()).throw(IntervalsError("keychain_unavailable"))))
    assert main(["--db", str(db), "--key-file", str(tmp_path / "none.json"), "--status-file", str(status)]) == 0
    assert json.loads(status.read_text())["skipped"].startswith("not_configured")

    class Unauthorized(FakeClient):
        def athlete(self, athlete_id):
            raise IntervalsError("unauthorized", 401)

    monkeypatch.setattr(intervals_mod, "IntervalsClient", Unauthorized)
    assert main(["--db", str(db), "--key-file", str(key), "--status-file", str(status)]) == 1
    result = json.loads(status.read_text())
    assert result["ok"] is False and result["error"] == "intervals:unauthorized"
    assert "k" * 20 not in status.read_text()


def test_basic_auth_uses_api_key_username():
    import base64
    from app.intervals import IntervalsClient
    header = IntervalsClient("secret123").headers["Authorization"]
    assert base64.b64decode(header.split()[1]).decode() == "API_KEY:secret123"

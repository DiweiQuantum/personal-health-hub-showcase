"""Nightscout ingest (2026-11-22). Fake HTTP; no network."""
import hashlib
import json
import os
import sqlite3
from datetime import datetime, timezone

import pytest

from app.db import Database
from app.nightscout_ingest import NotConfigured, main, read_secret, run
from app.raw_archive import RawArchive

NOW = datetime(2026, 11, 22, 12, 0, tzinfo=timezone.utc)


@pytest.fixture
def env(tmp_path):
    db = Database(tmp_path / "hub.sqlite3"); db.initialize(); db.close()
    secret = tmp_path / ".nightscout-api-secret"
    secret.write_text("API_SECRET=s3cr3t-value-123\n")
    os.chmod(secret, 0o600)
    return tmp_path / "hub.sqlite3", secret, tmp_path


def entries(n, start_ms, step_ms=300_000):
    rows = [{"_id": f"id{i}", "date": start_ms + i * step_ms, "sgv": 100 + i, "type": "sgv", "device": "Ottai",
             "direction": "Flat"} for i in range(n)]
    rows.append({"_id": "cal1", "date": start_ms, "type": "cal", "slope": 1})
    return rows


def test_read_secret_guards(tmp_path):
    with pytest.raises(NotConfigured, match="secret_missing"):
        read_secret(tmp_path / "none")
    p = tmp_path / "s"; p.write_text("API_SECRET=x\n"); os.chmod(p, 0o644)
    with pytest.raises(NotConfigured, match="unsafe_permissions"):
        read_secret(p)
    os.chmod(p, 0o600); p.write_text("OTHER=1\n")
    with pytest.raises(NotConfigured, match="incomplete"):
        read_secret(p)


def test_run_stores_l0_l1_idempotently_with_hashed_secret(env):
    db, secret, tmp = env
    calls = []
    start = int(NOW.timestamp() * 1000) - 3 * 3600 * 1000

    def fetch(url, headers):
        calls.append((url, headers))
        return entries(10, start)

    raw = RawArchive(tmp / "raw")
    first = run(db, secret_file=secret, raw_archive=raw, fetch=fetch, now=NOW)
    assert first["new"] == 10 and first["skipped"] == 1 and first["raw_archived"] == 1
    url, headers = calls[0]
    assert headers["api-secret"] == hashlib.sha1(b"s3cr3t-value-123").hexdigest()
    assert "s3cr3t" not in url and "s3cr3t" not in json.dumps(first)
    assert "find%5Bdate%5D%5B%24gte%5D=" in url                                   # 30-day window on the first run
    again = run(db, secret_file=secret, raw_archive=raw, fetch=fetch, now=NOW)
    assert again["new"] == 0 and again["raw_archived"] == 0
    assert f"%24gte%5D={int((NOW.timestamp() - 48 * 3600) * 1000)}&" in calls[1][0]   # then always the last 48 h
    con = sqlite3.connect(db)
    assert con.execute("SELECT COUNT(*), MIN(mg_dl), MAX(mg_dl), MAX(device) FROM cgm_readings").fetchone() == (10, 100.0, 109.0, "Ottai")
    con.close()


def test_main_status_never_contains_the_secret(env, monkeypatch):
    db, secret, tmp = env
    status = tmp / "status.json"
    assert main(["--db", str(db), "--secret-file", str(tmp / "none"), "--status-file", str(status)]) == 0
    assert json.loads(status.read_text())["skipped"] == "not_configured:secret_missing"
    import app.nightscout_ingest as mod

    def boom(url, headers):
        raise RuntimeError("nightscout_bad_response")

    monkeypatch.setattr(mod, "http_get_json", boom)
    assert main(["--db", str(db), "--secret-file", str(secret), "--status-file", str(status)]) == 1
    text = status.read_text()
    assert json.loads(text)["error"] == "nightscout_bad_response" and "s3cr3t" not in text

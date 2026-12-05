"""Disposable loopback staging/rollback for the actual app, without external services."""
from contextlib import contextmanager
import json
import os
from pathlib import Path
import socket
import subprocess
import sys
import threading
import time

import httpx
import pytest
import uvicorn
from fastapi.testclient import TestClient

from app.hubanalytics import energy, l2, scores
from app.main import create_app

DAY = "2026-01-03"
ENERGY = f"/api/analytics/energy?date={DAY}"
TRACK = "/api/activities/3/track"
LEGACY = "/api/activities/3"
HISTORY = "/api/routes/1"
MAP = "/api/maps/basemap.pmtiles"
AUTH = {"Authorization": "Bearer synthetic-energy-routes-test"}
KEY = AUTH["Authorization"].split()[1]
ROOT = Path(__file__).resolve().parents[1]


def rebuild(path, *options, check=True):
    return subprocess.run(
        [sys.executable, "-m", "app.hubanalytics.jobs", "--db", str(path), *options],
        env={**os.environ, "PYTHONPATH": str(ROOT / "backend")}, cwd=ROOT,
        check=check, capture_output=True, text=True, timeout=30,
    )


def fixture_data(db):
    coords = [[51.502, -0.125 + i * 0.0001] for i in range(96)]
    def semicircles(degrees):
        return round(degrees * 2**31 / 180)

    with db:
        for aid in range(1, 4):
            day = f"2026-01-0{aid}"
            db.execute("INSERT INTO activities(id,source_system,source_record_id,activity_type,start_time_utc,"
                       "duration_s,distance_m,average_hr_bpm) VALUES (?,?,?,?,?,?,?,?)",
                       (aid, "synthetic", str(aid), "Ride", day + "T00:00:00Z", 210, 650, 120 + aid))
            for name, values in {"LaTLnG": coords, "PoSiTiOn_LaT": [semicircles(51.502)] * 96,
                                 "Position_Long": [semicircles(p[1]) for p in coords],
                                 "Latitude": [51.502] * 96, "Longitude": [p[1] for p in coords],
                                 "unknownProviderRoute": coords,
                                 "Power": [160] * 96, "timestamp": list(range(96))}.items():
                db.execute("INSERT INTO activity_streams(activity_id,stream_name,unit,time_basis,values_json)"
                           " VALUES (?,?,?,'sample_index',?)", (aid, name, "provider", json.dumps(values)))
        l2.ensure_tables(db)
        db.execute(scores.DDL)
        db.execute("INSERT INTO derived_scores VALUES (?,?,?,?,?,?,?,?,?,?)",
                   (DAY, "recovery", 80, 1, "[]", "[]", None, "synthetic", "synthetic", "synthetic"))
        db.execute("INSERT INTO derived_daily_health"
                   " (date_local,sleep_s,sleep_efficiency,sessions,sources_json,params_hash,algorithm_version,computed_at)"
                   " VALUES (?,?,?,?,?,?,?,?)", (DAY, 28800, 0.875, 0, "{}", "synthetic", "synthetic", "synthetic"))
    return coords


@contextmanager
def loopback(app):
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        server = uvicorn.Server(uvicorn.Config(app, log_level="error", access_log=False, lifespan="off"))
        thread = threading.Thread(target=server.run, kwargs={"sockets": [sock]}, daemon=True)
        port = sock.getsockname()[1]
        thread.start()
        try:
            deadline = time.monotonic() + 5
            while not server.started and thread.is_alive() and time.monotonic() < deadline:
                time.sleep(.01)
            assert server.started
            with httpx.Client(base_url=f"http://127.0.0.1:{port}", trust_env=False) as client:
                yield client
        finally:
            server.should_exit = True
            thread.join(timeout=5)
            assert not thread.is_alive()
            app.state.database.close()


def assert_private(response):
    assert response.headers["cache-control"] == "private, no-store"
    assert {x.strip().lower() for x in response.headers["vary"].split(",")} == {
        "authorization", "cookie", "cf-access-jwt-assertion",
    }


def test_loopback_explicit_rebuild_masked_reads_and_rollback(tmp_path, monkeypatch):
    monkeypatch.delenv("PERSONAL_HEALTH_HUB_MAP_DIR", raising=False)
    path = tmp_path / "synthetic.sqlite3"
    app = create_app(path, read_token=KEY)
    db = app.state.database.connection
    coords = fixture_data(db)
    original = db.execute("SELECT count(*) FROM activity_streams").fetchone()[0]
    with loopback(app) as client:
        assert client.get("/health").json()["status"] == "ok"
        for url in (ENERGY, TRACK, LEGACY, HISTORY, MAP):
            assert client.get(url).status_code == 401
            assert client.get(url, headers={"Authorization": "Bearer incorrect"}).status_code == 401
        assert client.head(MAP).status_code == 401
        assert client.head(MAP, headers=AUTH).status_code == 404
        assert client.get(ENERGY, headers=AUTH).json()["missing_reasons"] == ["energy_not_computed"]
        assert client.get(TRACK, headers=AUTH).json()["reason"] == "routes_not_built"
        assert client.get(HISTORY, headers=AUTH).status_code == 404
        assert client.get("/api/analytics/energy?date=2026-02-31", headers=AUTH).status_code == 422
        assert db.execute("SELECT count(*) FROM sqlite_master WHERE name IN ('derived_daily_energy','routes')").fetchone()[0] == 0

        for _ in range(2):
            summary = json.loads(rebuild(path, "--start", "2026-01-01", "--end", DAY).stdout)
            assert summary == {"energy": {"days": 3, "algorithm_version": energy.ALGORITHM_VERSION,
                                          "evidence_level": "custom_unvalidated"}, "routes": {"route_count": 1}}
        energy_response, track_response, history_response, legacy_response = [
            client.get(url, headers=AUTH) for url in (ENERGY, TRACK, HISTORY, LEGACY)
        ]
        for response in (energy_response, track_response, history_response, legacy_response):
            assert response.status_code == 200
            assert_private(response)
        track = track_response.json()
        assert track["mask_m"] == 200
        points = [p[:2] for segment in track["segments"] for p in segment]
        assert 0 < len(points) < len(coords)
        # The fixture is a straight, eastbound line: both trimmed ends move inward.
        assert coords[0][1] + .002 < points[0][0] < points[-1][0] < coords[-1][1] - .002
        by_date = {row["date_local"]: row for row in history_response.json()["items"]}
        assert energy_response.json()["wake_value"] == pytest.approx(86.5)
        assert by_date[DAY]["wake_energy"] == energy_response.json()["wake_value"]
        assert by_date["2026-01-01"]["wake_energy"] is None
        assert {s["stream_name"] for s in legacy_response.json()["streams"]} == {"Power", "timestamp"}
        assert db.execute("SELECT count(*) FROM activity_streams").fetchone()[0] == original

    # Restart the synthetic app with a changed mask before rebuilding. Coordinates
    # from the old cache must not surface under the new settings.
    monkeypatch.setenv("PERSONAL_HEALTH_HUB_TRACK_MASK_M", "250")
    app = create_app(path, read_token=KEY)
    with loopback(app) as client:
        stale = client.get(TRACK, headers=AUTH).json()
        assert stale["reason"] == "mask_cache_not_current" and not stale["segments"]
        rebuild(path, "--only", "routes")
        assert client.get(TRACK, headers=AUTH).json()["segments"]

    monkeypatch.setenv("PERSONAL_HEALTH_HUB_DISABLE_ENERGY_ROUTES", "1")
    app = create_app(path, read_token=KEY)
    with loopback(app) as client:
        for url in (ENERGY, TRACK, HISTORY, MAP):
            assert client.get(url, headers=AUTH).status_code == 404
        assert client.get("/health").status_code == 200
        legacy = client.get(LEGACY, headers=AUTH)
        assert {s["stream_name"] for s in legacy.json()["streams"]} == {"Power", "timestamp"}
        assert_private(legacy)
        assert app.state.database.connection.execute("SELECT count(*) FROM routes").fetchone()[0] == 1


def test_integrated_basemap_ranges_and_static_isolation(tmp_path, monkeypatch):
    # Minimal synthetic vector header for HTTP-path coverage; no actual tiles.
    archive = tmp_path / "basemap.pmtiles"
    header = bytearray(b"PMTiles\x03" + b"\0" * 119)
    header[99:102] = bytes([1, 0, 15])
    archive.write_bytes(header)
    archive.chmod(0o600)
    monkeypatch.setenv("PERSONAL_HEALTH_HUB_MAP_DIR", str(tmp_path))
    app = create_app(tmp_path / "map.sqlite3", read_token=KEY)
    try:
        with TestClient(app) as client:
            assert client.get("/app/basemap.pmtiles").status_code == 404
            assert client.get(MAP, headers={"Range": "bytes=0-7"}).status_code == 401
            head = client.head(MAP, headers=AUTH)
            assert head.status_code == 200 and int(head.headers["content-length"]) == len(header)
            response = client.get(MAP, headers={**AUTH, "Range": "bytes=0-7"})
            assert response.status_code == 206 and response.content == bytes(header[:8])
            assert response.headers["content-range"] == f"bytes 0-7/{len(header)}"
            assert response.headers["cross-origin-resource-policy"] == "same-origin"
            assert_private(response)
            assert client.get(MAP, headers={**AUTH, "Range": "bytes=0-7,8-10"}).status_code == 416
            archive.chmod(0o644)
            assert client.get(MAP, headers={**AUTH, "Range": "bytes=0-7"}).status_code == 404
    finally:
        app.state.database.close()
    alias = tmp_path / "app-root-alias"
    alias.symlink_to(ROOT / "backend/app/web", target_is_directory=True)
    monkeypatch.setenv("PERSONAL_HEALTH_HUB_MAP_DIR", str(alias))
    with pytest.raises(ValueError, match="outside_web_root"):
        create_app(tmp_path / "should-not-serve.sqlite3", read_token=KEY)


def test_writer_refuses_missing_uninitialized_and_unmasked_db(tmp_path, monkeypatch):
    path = tmp_path / "not-created.sqlite3"
    assert rebuild(path, "--only", "routes", check=False).returncode == 2
    assert not path.exists()
    path.touch()
    assert rebuild(path, "--only", "routes", check=False).returncode == 2
    assert path.stat().st_size == 0
    monkeypatch.setenv("PERSONAL_HEALTH_HUB_TRACK_MASK_M", "0")
    assert rebuild(path, "--only", "routes", check=False).returncode == 2
    with pytest.raises(ValueError, match="must_be_positive"):
        create_app(tmp_path / "unmasked.sqlite3", read_token=KEY)

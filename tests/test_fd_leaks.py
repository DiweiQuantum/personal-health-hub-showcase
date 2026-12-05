"""File-descriptor regression guard: repeated requests, jobs and short-lived threads must not accumulate
open files. A real uvicorn server is used so that the worker-thread pool behaves as in production."""
import os
import socket
import threading
import time
from concurrent.futures import ThreadPoolExecutor

import httpx
import pytest
import uvicorn
from fastapi.testclient import TestClient

from app.db import Database
from app.hubanalytics.energy_refresh import EnergyRefreshWorker, ensure_refresh_schema
from app.main import create_app
from test_extras_integration import AUTH, hub, refresh_extras
from test_raw_batch_limit_500 import TOKEN, post, record

PATHS = ("/api/analytics/alerts?days=7", "/api/analytics/fueling", "/api/rides/1/glucose",
         "/api/analytics/power-curve?compare=last_year", "/api/reviews/weekly", "/api/sleep/bedtime",
         "/api/route-temperature/1", "/api/training-plan", "/api/coach/training-advice")
CALLS = 500
SLACK = 6          # a few sockets may still be closing when counted


def open_files() -> int:
    return len(os.listdir("/dev/fd"))


def settle(limit: int) -> int:
    for _ in range(100):
        if open_files() <= limit:
            break
        time.sleep(0.05)
    return open_files()


@pytest.fixture
def served(tmp_path):
    app, db, day = hub(tmp_path)
    assert set(refresh_extras.refresh(db, day).values()) == {"ok"}
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        url = f"http://127.0.0.1:{sock.getsockname()[1]}"
        server = uvicorn.Server(uvicorn.Config(app, log_level="error", access_log=False))
        thread = threading.Thread(target=server.run, kwargs={"sockets": [sock]}, daemon=True)
        thread.start()
        try:
            for _ in range(100):
                if server.started:
                    break
                time.sleep(0.05)
            yield url, db, day
        finally:
            server.should_exit = True
            thread.join(timeout=10)
            app.state.reader.close_all()
            app.state.database.close()


def hammer(url: str, paths, calls: int) -> set[int]:
    limits = httpx.Limits(max_connections=8, max_keepalive_connections=8)
    with httpx.Client(base_url=url, headers=AUTH, limits=limits, timeout=30) as client:
        with ThreadPoolExecutor(8) as pool:
            return set(pool.map(lambda i: client.get(paths[i % len(paths)]).status_code, range(calls)))


@pytest.mark.parametrize("path", PATHS)
def test_repeated_calls_do_not_accumulate_files(served, path):
    url, _, _ = served
    hammer(url, PATHS, 200)                      # warm the worker pool and its per-thread connections
    hammer(url, (path,), 50)
    before = open_files()
    codes = hammer(url, (path,), CALLS)
    assert codes <= {200, 404}
    assert settle(before + SLACK) <= before + SLACK


def test_repeated_writes_and_jobs_do_not_accumulate_files(served):
    url, db, day = served
    with httpx.Client(base_url=url, headers=AUTH, timeout=30) as client:
        def write():
            assert client.put("/api/sleep/bedtime-settings", json={"enabled": True, "time": "21:30"}).status_code == 200
            assert client.post("/api/training-plan/generate").status_code == 200

        for _ in range(20):
            write()
        refresh_extras.refresh(db, day)
        before = open_files()
        for _ in range(CALLS // 2):
            write()
        for _ in range(50):
            refresh_extras.refresh(db, day)
        assert settle(before + SLACK) <= before + SLACK


def test_offline_map_ranges_and_energy_worker_do_not_accumulate_files(tmp_path, monkeypatch):
    maps = tmp_path / "maps"
    maps.mkdir()
    header = bytearray(b"PMTiles\x03" + bytes(119))
    header[99], header[100], header[101] = 1, 0, 14
    basemap = maps / "basemap.pmtiles"
    basemap.write_bytes(bytes(header) + bytes(4096))
    basemap.chmod(0o600)
    monkeypatch.setenv("PERSONAL_HEALTH_HUB_MAP_DIR", str(maps))
    app, db, day = hub(tmp_path)
    worker = EnergyRefreshWorker(app.state.database.path, coalesce_seconds=0)
    ensure_refresh_schema(db)
    with TestClient(app) as client:
        def request(i):
            headers = {**AUTH, "Range": ["bytes=0-126", "bytes=200-300", "bytes=999999-"][i % 3]}
            return client.get("/api/maps/basemap.pmtiles", headers=headers).status_code

        def refresh():
            worker.enqueue([day], now=0)
            worker.run_once(now=10**10)

        assert {request(i) for i in range(30)} == {206, 416}
        for _ in range(5):
            refresh()
        before = open_files()
        for i in range(CALLS):
            request(i)
        for _ in range(100):
            refresh()
        assert settle(before + SLACK) <= before + SLACK
    app.state.reader.close_all()
    app.state.database.close()


def test_repeated_raw_uploads_on_the_hub_app_do_not_accumulate_files(tmp_path, monkeypatch):
    monkeypatch.setenv("HEALTHKIT_INGESTION_TOKEN", TOKEN)
    app = create_app(tmp_path / "raw.sqlite3", enable_raw=True, read_token="x")
    with TestClient(app) as client:
        def upload(first):
            for i in range(first, first + 5):
                response, _, _ = post(client, [record(i)])
                assert response.status_code == 200, response.text

        upload(0)
        before = open_files()
        for n in range(1, CALLS // 5 + 1):
            upload(n * 5)
        assert settle(before + SLACK) <= before + SLACK
    app.state.reader.close_all()
    app.state.database.close()


def test_short_lived_threads_reuse_a_bounded_number_of_files(tmp_path):
    database = Database(tmp_path / "t.sqlite3")
    database.initialize()
    reader = database.reader()

    def once():
        thread = threading.Thread(target=lambda: reader.execute("select 1").fetchone())
        thread.start()
        thread.join()

    for _ in range(20):
        once()
    before = open_files()
    for _ in range(CALLS):
        once()
    assert open_files() <= before + SLACK
    reader.close_all()
    database.close()

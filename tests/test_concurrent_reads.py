"""Parallel page loads must not share one sqlite3 connection (2026-11-23 regression)."""
from concurrent.futures import ThreadPoolExecutor

from fastapi.testclient import TestClient

from app.main import create_app
from test_l3 import READ, hub  # noqa: F401  (fixture)

PATHS = ["/api/analytics/baselines?metric=restingHR", "/api/analytics/training-load", "/api/analytics/daily?days=60",
         "/api/analytics/scores?days=60", "/api/analytics/periods", "/api/hub/status", "/api/activities?limit=50"]


def test_parallel_reads_are_consistent(hub):
    db, tmp_path, _ = hub
    app = create_app(tmp_path / "hub.sqlite3", read_token=READ)
    client = TestClient(app)
    auth = {"Authorization": f"Bearer {READ}"}
    expected = {p: client.get(p, headers=auth).json() for p in PATHS}

    def fetch(i):
        p = PATHS[i % len(PATHS)]
        r = client.get(p, headers=auth)
        return p, r.status_code, r.json()

    with ThreadPoolExecutor(max_workers=16) as pool:
        results = list(pool.map(fetch, range(280)))
    for p, code, body in results:
        assert code == 200, (p, code)
        if p != "/api/hub/status":                     # status carries a timestamp
            assert body == expected[p], p
    app.state.database.close()

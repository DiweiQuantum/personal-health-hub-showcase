"""Test-session safety: never let the suite open a real hub database.

app.main builds a module-level app on import, and with PERSONAL_HEALTH_HUB_DB unset
it opens ~/Library/Application Support/PersonalHealthHub/runtime/health-hub.sqlite3,
whose initialize() takes a full backup next to it (about 360 MB per test run).
Point the default at a throwaway file before any test module imports the app.
"""
import os
import tempfile
from pathlib import Path

import pytest

_SESSION_DIR = Path(tempfile.mkdtemp(prefix="phh-tests-"))
os.environ["PERSONAL_HEALTH_HUB_DB"] = str(_SESSION_DIR / "module-level-app.sqlite3")
os.environ.pop("PERSONAL_HEALTH_HUB_READ_TOKEN", None)
for name in ("MAP_DIR", "TRACK_MASK_M", "DISABLE_ENERGY_ROUTES"):
    os.environ.pop(f"PERSONAL_HEALTH_HUB_{name}", None)
# Secrets files: never fall back to the real ones (the coach config holds a live API key since 2026-11-22).
os.environ["PERSONAL_HEALTH_HUB_COACH_CONFIG"] = str(_SESSION_DIR / "no-ai-coach.json")
os.environ["PERSONAL_HEALTH_HUB_ACCESS_CONFIG"] = str(_SESSION_DIR / "no-access-jwt.json")
os.environ["PERSONAL_HEALTH_HUB_AMAP_ENV"] = str(_SESSION_DIR / "no-amap.env")


@pytest.fixture(autouse=True)
def isolate_standalone_ride_map_registration(request, monkeypatch):
    # The isolated P2 contract suites inject their own map directory and wake
    # adapter. The integration suite exercises the real defaults separately.
    if request.path.name in {"test_ride_routes.py", "test_ride_map_browser.py"}:
        monkeypatch.setenv("PERSONAL_HEALTH_HUB_DISABLE_ENERGY_ROUTES", "1")


@pytest.fixture(autouse=True)
def close_databases_opened_by_the_test(monkeypatch):
    """Tests build many apps and rarely close them; the connections stayed open for the whole session and
    brought the process close to the 256-descriptor default ("Too many open files"). Close, after each test,
    every Database it created (and its per-thread readers)."""
    from app.db import Database

    created, original = [], Database.__init__

    def tracking(self, *args, **kwargs):
        original(self, *args, **kwargs)
        created.append(self)

    monkeypatch.setattr(Database, "__init__", tracking)
    yield
    for database in created:
        database.close()

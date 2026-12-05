"""Retry a scheduled job step while another writer (usually a long ingest) holds the database."""
from __future__ import annotations

import sqlite3
import sys
import time
from typing import Any, Callable

DELAYS_S = (30, 60, 120, 120, 120, 120)
BUDGET_S = 600                       # no further wait starts when it would end after this
LOCKED = ("database is locked", "database table is locked", "database is busy")


def deadline() -> float:
    return time.monotonic() + BUDGET_S


def retry_locked(step: Callable[[], Any], *, connection: sqlite3.Connection | None = None, until: float | None = None) -> Any:
    """step() again after a lock, with growing waits; any other error, and the last lock, is raised. The step must be
    safe to repeat; `connection` is rolled back before each repeat. Jobs with several steps share one `until`."""
    until = deadline() if until is None else until
    delays = iter(DELAYS_S)
    while True:
        try:
            return step()
        except sqlite3.OperationalError as error:
            delay = next(delays, None)
            if not str(error).startswith(LOCKED) or delay is None or time.monotonic() + delay > until:
                raise
            if connection is not None:
                connection.rollback()
            print(f"database_locked retry_in={delay}s", file=sys.stderr, flush=True)
            time.sleep(delay)

"""Synthetic candidate factory; never imported by the production entrypoint."""
from collections.abc import Iterator
from contextlib import contextmanager
import hmac
from pathlib import Path
from tempfile import TemporaryDirectory

from fastapi import FastAPI, Header, HTTPException

from app.healthkit import create_healthkit_app

from .analytics.fastapi_contract_app import register_analytics
from .projection import read_sdnn


@contextmanager
def create_candidate(*, expected_token: str) -> Iterator[FastAPI]:
    """Make one TestClient app with a newly allocated database, not a supplied path."""
    if not expected_token:
        raise ValueError('a nonempty synthetic test token is required')

    def authorize(x_healthkit_token: str | None = Header(default=None)) -> None:
        if not x_healthkit_token or not hmac.compare_digest(x_healthkit_token.encode(), expected_token.encode()):
            raise HTTPException(status_code=401, detail='unauthorized')

    with TemporaryDirectory(prefix='phh-synthetic-p0-') as temp:
        path = Path(temp) / 'outbox.sqlite3'
        app = create_healthkit_app(path, expected_token=expected_token)
        try:
            app.state.data_mode = 'synthetic_only'
            register_analytics(app, authorize=authorize, read_outbox=lambda: read_sdnn(path))
            yield app
        finally:
            app.state.healthkit_store.connection.close()

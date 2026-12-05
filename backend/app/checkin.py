"""Authenticated daily subjective check-ins, keyed by Hong Kong calendar day."""
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

from fastapi import FastAPI, HTTPException, Query
from pydantic import BaseModel, ConfigDict, Field, StrictInt


def today_hkt() -> date:
    return datetime.now(ZoneInfo('Asia/Hong_Kong')).date()


class Checkin(BaseModel):
    model_config = ConfigDict(extra='forbid')

    feel: StrictInt = Field(ge=1, le=5)
    note: str | None = Field(default=None, max_length=500)


def initialize(connection):
    connection.execute('''CREATE TABLE IF NOT EXISTS subjective_checkin (
        date_local TEXT NOT NULL PRIMARY KEY,
        feel INTEGER NOT NULL CHECK(typeof(feel)='integer' AND feel BETWEEN 1 AND 5),
        note TEXT, created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
        updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP)''')
    connection.commit()


def register_checkin_routes(app: FastAPI, reader, auth):
    @app.put('/api/checkin/{date_local}', dependencies=auth)
    def save_checkin(date_local: str, body: Checkin):
        try:
            if date.fromisoformat(date_local).isoformat() != date_local:
                raise ValueError()
        except ValueError:
            raise HTTPException(status_code=422, detail='expected YYYY-MM-DD') from None
        supplied = 'note' in body.model_fields_set
        with reader:
            reader.execute('''INSERT INTO subjective_checkin(date_local,feel,note) VALUES(?,?,?)
                ON CONFLICT(date_local) DO UPDATE SET feel=excluded.feel,
                note=CASE WHEN ? THEN excluded.note ELSE subjective_checkin.note END,
                updated_at=CURRENT_TIMESTAMP''', (date_local, body.feel, body.note, supplied))
            row = reader.execute('SELECT * FROM subjective_checkin WHERE date_local=?', (date_local,)).fetchone()
        return dict(row)

    @app.get('/api/checkin', dependencies=auth)
    def checkins(days: int = Query(30, ge=1, le=365)):
        today = today_hkt()
        rows = reader.execute('SELECT * FROM subjective_checkin WHERE date_local BETWEEN ? AND ? ORDER BY date_local',
                              ((today - timedelta(days=days-1)).isoformat(), today.isoformat())).fetchall()
        return {'today': today.isoformat(), 'items': [dict(row) for row in rows]}

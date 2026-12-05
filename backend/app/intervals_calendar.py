"""Calendar writes on intervals.icu (events API). Used only for the user's confirmed training drafts.

OFF unless PERSONAL_HEALTH_HUB_INTERVALS_PUSH == "yes"; the key comes from the keychain exactly as the sync
job reads it and is never printed. Not exercised against the real service by any test.
"""
from __future__ import annotations

import os

import httpx

from .intervals import IntervalsClient, IntervalsError

FLAG = "PERSONAL_HEALTH_HUB_INTERVALS_PUSH"


class IntervalsCalendar:
    def __init__(self, client: IntervalsClient, athlete_id: str = "0", transport=httpx.request):
        self.client, self.athlete_id, self.transport = client, athlete_id, transport

    def _send(self, method: str, path: str, body: dict | None = None) -> object:
        try:
            response = self.transport(method, f"{self.client.base_url}{path}", headers=self.client.headers, json=body,
                                      timeout=self.client.timeout)
        except httpx.HTTPError as exc:
            raise IntervalsError("transport") from exc
        if response.status_code >= 400:
            raise IntervalsError("http_error", response.status_code)
        try:
            return response.json() if response.content else {}
        except ValueError as exc:
            raise IntervalsError("invalid_json", response.status_code) from exc

    def list_events(self, oldest: str, newest: str) -> list[dict]:
        got = self.client.calendar(self.athlete_id, oldest, newest)
        if not isinstance(got, list):
            raise IntervalsError("invalid_json")
        return got

    def create_event(self, event: dict) -> str:
        got = self._send("POST", f"/api/v1/athlete/{self.athlete_id}/events", event)
        if not isinstance(got, dict) or got.get("id") is None:
            raise IntervalsError("invalid_json")
        return str(got["id"])

    def delete_event(self, event_id: str) -> None:
        if not event_id.isdigit():
            raise IntervalsError("invalid_event_id")
        self._send("DELETE", f"/api/v1/athlete/{self.athlete_id}/events/{event_id}")


def calendar_from_environment() -> IntervalsCalendar | None:
    if os.environ.get(FLAG, "") != "yes":
        return None
    try:
        return IntervalsCalendar(IntervalsClient(IntervalsClient.key_from_keychain()))
    except (IntervalsError, OSError):
        return None

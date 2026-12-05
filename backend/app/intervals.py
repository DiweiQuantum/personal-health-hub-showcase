from __future__ import annotations

import base64
import json
import subprocess
from dataclasses import dataclass
from urllib.parse import urlencode

import httpx


@dataclass
class IntervalsError(Exception):
    category: str
    status_code: int | None = None


class IntervalsClient:
    def __init__(self, api_key: str, base_url: str = "https://intervals.icu", timeout: float = 20.0):
        self.base_url = base_url.rstrip("/")
        self.timeout = timeout
        token = base64.b64encode(f"API_KEY:{api_key}".encode()).decode()
        self.headers = {"Accept": "application/json", "Authorization": f"Basic {token}", "User-Agent": "personal-health-hub/0.1"}

    @staticmethod
    def key_from_keychain(service: str = "personal-health-hub.intervals-icu.api-key", account: str = "hub") -> str:
        result = subprocess.run(["security", "find-generic-password", "-s", service, "-a", account, "-w"], capture_output=True, text=True, timeout=15, check=False)
        if result.returncode != 0 or not result.stdout.strip():
            raise IntervalsError("keychain_unavailable")
        return result.stdout.rstrip("\r\n")

    def get(self, path: str, params: dict[str, str] | None = None) -> object:
        url = f"{self.base_url}{path}"
        try:
            response = httpx.get(url, headers=self.headers, params=params, timeout=self.timeout)
        except httpx.TimeoutException as exc:
            raise IntervalsError("timeout") from exc
        except httpx.HTTPError as exc:
            raise IntervalsError("transport") from exc
        if response.status_code in (401, 403, 404, 429):
            category = {401: "unauthorized", 403: "forbidden", 404: "not_found", 429: "rate_limited"}[response.status_code]
            raise IntervalsError(category, response.status_code)
        if response.status_code >= 500:
            raise IntervalsError("remote_server", response.status_code)
        if response.status_code >= 400:
            raise IntervalsError("http_error", response.status_code)
        try:
            return response.json()
        except json.JSONDecodeError as exc:
            raise IntervalsError("invalid_json", response.status_code) from exc

    def athlete(self, athlete_id: str = "0") -> object:
        return self.get(f"/api/v1/athlete/{athlete_id}")

    def activities(self, athlete_id: str, oldest: str, newest: str) -> object:
        return self.get(f"/api/v1/athlete/{athlete_id}/activities", {"oldest": oldest, "newest": newest})

    def wellness(self, athlete_id: str, oldest: str, newest: str) -> object:
        return self.get(f"/api/v1/athlete/{athlete_id}/wellness", {"oldest": oldest, "newest": newest})

    def fitness_events(self, athlete_id: str) -> object:
        return self.get(f"/api/v1/athlete/{athlete_id}/fitness-model-events")

    def calendar(self, athlete_id: str, oldest: str, newest: str) -> object:
        return self.get(f"/api/v1/athlete/{athlete_id}/events", {"oldest": oldest, "newest": newest})

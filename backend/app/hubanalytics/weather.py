"""Optional wind lookup. OFF by default and not wired to anything: it would send an approximate ride
location to an outside service, which needs the user's approval first.

Only when PERSONAL_HEALTH_HUB_WEATHER_ENABLED == "yes" does fetch_wind() make a request, to the Open-Meteo
archive API, carrying latitude / longitude rounded to 0.1 degree (about 11 km) and the date. No identifiers,
no exact track, no time of day.
"""
from __future__ import annotations

import json
import os
import urllib.parse
import urllib.request
from datetime import date
from typing import Any, Callable

ENDPOINT = "https://archive-api.open-meteo.com/v1/archive"
FLAG = "PERSONAL_HEALTH_HUB_WEATHER_ENABLED"
COORD_STEP_DECIMALS = 1


def enabled() -> bool:
    return os.environ.get(FLAG, "") == "yes"


def request_url(latitude: float, longitude: float, day: date) -> str:
    if not (-90 <= latitude <= 90 and -180 <= longitude <= 180):
        raise ValueError("coordinates out of range")
    return ENDPOINT + "?" + urllib.parse.urlencode({
        "latitude": f"{latitude:.{COORD_STEP_DECIMALS}f}", "longitude": f"{longitude:.{COORD_STEP_DECIMALS}f}",
        "start_date": day.isoformat(), "end_date": day.isoformat(),
        "hourly": "wind_speed_10m,wind_direction_10m", "timezone": "UTC"})


def _open(url: str) -> bytes:
    request = urllib.request.Request(url, headers={"User-Agent": "weather-client"})
    with urllib.request.urlopen(request, timeout=10) as response:
        return response.read(1_000_000)


def fetch_wind(latitude: float, longitude: float, day: date,
               opener: Callable[[str], bytes] = _open) -> dict[str, Any] | None:
    """None when disabled or the lookup fails."""
    if not enabled():
        return None
    try:
        hourly = json.loads(opener(request_url(latitude, longitude, day)))["hourly"]
        return {"time_utc": hourly["time"], "wind_speed_kmh": hourly["wind_speed_10m"],
                "wind_direction_deg": hourly["wind_direction_10m"]}
    except (OSError, ValueError, KeyError, TypeError):
        return None

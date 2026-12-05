"""Versioned synthetic fixtures for the isolated analytics API.

The fixture boundary is deliberate: this module contains generated values only;
it does not read HealthKit, Garmin, SQLite, environment credentials, or files.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, timedelta
from typing import Mapping

from .load import DailyObservation


FIXTURE_VERSION = "synthetic-fixtures-v1"


@dataclass(frozen=True)
class SyntheticFixture:
    name: str
    daily_observations: Mapping[date, DailyObservation]
    recovery_current: tuple[dict[str, object], ...]
    recovery_baseline: tuple[dict[str, object], ...]
    description: str


def _daily_observations(*, missing_day: bool = False) -> dict[date, DailyObservation]:
    start = date(2026, 1, 1)
    tss_values = (45.0, 60.0, 0.0, 80.0, 55.0, 35.0, 70.0, 40.0, 65.0, 50.0, 0.0, 75.0, 45.0, 60.0)
    observations: dict[date, DailyObservation] = {}
    for index, tss in enumerate(tss_values):
        day = start + timedelta(days=index)
        if missing_day and index == 7:
            continue
        observations[day] = DailyObservation.rest() if tss == 0 else DailyObservation.complete(tss)
    return observations


def _recovery_samples(*, baseline_days: int = 7, current_hrv: float | None = 58.0) -> tuple[tuple[dict[str, object], ...], tuple[dict[str, object], ...]]:
    baseline: list[dict[str, object]] = []
    for index in range(baseline_days):
        baseline.append({
            "date": date(2025, 12, 25) + timedelta(days=index),
            "hrv": 50.0 + index,
            "resting_hr": 60.0 - index * 0.2,
            "sleep_hours": 7.5 + index * 0.05,
        })
    current = ({
        "date": date(2026, 1, 15),
        "hrv": current_hrv,
        "resting_hr": 57.0,
        "sleep_hours": 8.0,
    },)
    return tuple(current), tuple(baseline)


def get_fixture(name: str = "complete") -> SyntheticFixture:
    current, baseline = _recovery_samples()
    fixtures = {
        "complete": SyntheticFixture(
            name="complete",
            daily_observations=_daily_observations(),
            recovery_current=current,
            recovery_baseline=baseline,
            description="14 complete synthetic daily observations and a 7-day synthetic baseline",
        ),
        "missing_day": SyntheticFixture(
            name="missing_day",
            daily_observations=_daily_observations(missing_day=True),
            recovery_current=current,
            recovery_baseline=baseline,
            description="one omitted daily observation; omission is unknown, not rest",
        ),
        "missing_baseline": SyntheticFixture(
            name="missing_baseline",
            daily_observations=_daily_observations(),
            recovery_current=current,
            recovery_baseline=_recovery_samples(baseline_days=3)[1],
            description="only three baseline samples; readiness is withheld",
        ),
        "missing_current": SyntheticFixture(
            name="missing_current",
            daily_observations=_daily_observations(),
            recovery_current=_recovery_samples(current_hrv=None)[0],
            recovery_baseline=baseline,
            description="current HRV is unavailable; readiness is withheld",
        ),
    }
    try:
        return fixtures[name]
    except KeyError as exc:
        raise ValueError("unknown synthetic fixture") from exc


def fixture_catalog() -> list[dict[str, str]]:
    return [
        {"name": name, "fixture_version": FIXTURE_VERSION, "description": get_fixture(name).description}
        for name in ("complete", "missing_day", "missing_baseline", "missing_current")
    ]

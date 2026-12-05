from __future__ import annotations

import math
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone, tzinfo
from typing import Any, Iterable, Literal, Mapping, Sequence
from zoneinfo import ZoneInfo

from .events import DEFAULT_MAX_POWER_W


@dataclass(frozen=True)
class FTPEntry:
    version: str
    effective_from: datetime
    watts: float


@dataclass(frozen=True)
class RollingWindow:
    end: datetime
    average_power_w: float
    coverage_seconds: float
    quality: tuple[str, ...]


@dataclass(frozen=True)
class PowerMetrics:
    normalized_power_w: float | None
    intensity_factor: float | None
    tss: float | None
    moving_seconds: float
    elapsed_seconds: float
    duration_mode: str
    ftp_watts: float | None
    ftp_version: str | None
    valid_window_count: int
    coverage_fraction: float
    quality: tuple[str, ...]


@dataclass(frozen=True)
class DailyLoad:
    date: date
    observation_state: str
    tss: float | None
    ctl_morning: float | None
    atl_morning: float | None
    tsb_morning: float | None
    ctl_end: float | None
    atl_end: float | None
    tsb_end: float | None
    quality: tuple[str, ...]

    @property
    def state(self) -> str:
        """Short alias for callers that use ``state`` in serialized records."""
        return self.observation_state


ObservationState = Literal[
    "observation_complete", "explicit_rest_day", "missing_unknown"
]
OBSERVATION_COMPLETE: ObservationState = "observation_complete"
EXPLICIT_REST_DAY: ObservationState = "explicit_rest_day"
MISSING_UNKNOWN: ObservationState = "missing_unknown"


@dataclass(frozen=True)
class DailyObservation:
    """A daily observation whose absence is never interpreted as rest."""

    state: ObservationState
    tss: float | None = None
    observed_at: datetime | None = None

    def __post_init__(self) -> None:
        if self.state not in {OBSERVATION_COMPLETE, EXPLICIT_REST_DAY, MISSING_UNKNOWN}:
            raise ValueError(f"invalid daily observation state: {self.state}")
        if self.state == MISSING_UNKNOWN:
            if self.tss is not None:
                raise ValueError("missing_unknown cannot carry TSS")
            return
        if self.state == EXPLICIT_REST_DAY:
            if self.tss not in (None, 0, 0.0):
                raise ValueError("explicit_rest_day must have TSS=0")
            object.__setattr__(self, "tss", 0.0)
            return
        if self.tss is None or not math.isfinite(float(self.tss)) or self.tss < 0:
            raise ValueError("observation_complete requires finite non-negative TSS")
        object.__setattr__(self, "tss", float(self.tss))

    @classmethod
    def complete(cls, tss: float, *, observed_at: datetime | None = None) -> "DailyObservation":
        return cls(OBSERVATION_COMPLETE, tss, observed_at)

    @classmethod
    def rest(cls, *, observed_at: datetime | None = None) -> "DailyObservation":
        return cls(EXPLICIT_REST_DAY, 0.0, observed_at)

    @classmethod
    def missing(cls) -> "DailyObservation":
        return cls(MISSING_UNKNOWN)


@dataclass(frozen=True)
class _Point:
    timestamp: datetime
    power: float | None
    valid: bool
    paused: bool


def _dt(value: Any) -> datetime:
    if isinstance(value, datetime):
        parsed = value
    else:
        parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def _points(samples: Iterable[Any], max_power_w: float) -> tuple[list[_Point], set[str]]:
    out: list[_Point] = []
    issues: set[str] = set()
    for sample in samples:
        if hasattr(sample, "timestamp") and hasattr(sample, "value"):
            timestamp, raw_power = sample.timestamp, sample.value
            paused = bool(getattr(sample, "timer_paused", False))
        else:
            timestamp = sample.get("timestamp")
            raw_power = sample.get("power", sample.get("power_w"))
            paused = bool(sample.get("timer_paused", sample.get("paused", False)))
        try:
            timestamp = _dt(timestamp)
        except (TypeError, ValueError):
            issues.add("invalid_timestamp")
            continue
        try:
            power = float(raw_power)
            valid = math.isfinite(power) and 0 <= power <= max_power_w
        except (TypeError, ValueError, OverflowError):
            power, valid = None, False
        if not valid:
            issues.add("invalid_power")
        out.append(_Point(timestamp, power if valid else None, valid, paused))
    out.sort(key=lambda p: p.timestamp)
    return out, issues


def select_ftp(history: Sequence[FTPEntry], activity_start: datetime) -> FTPEntry:
    start = _dt(activity_start)
    candidates = [x for x in history if _dt(x.effective_from) <= start]
    if not candidates:
        raise ValueError("no FTP version effective at activity start")
    selected = max(candidates, key=lambda x: _dt(x.effective_from))
    if selected.watts <= 0:
        raise ValueError("FTP must be positive")
    return selected


def _intervals(points: list[_Point], max_gap_seconds: float) -> list[tuple[datetime, datetime, float]]:
    intervals: list[tuple[datetime, datetime, float]] = []
    for left, right in zip(points, points[1:]):
        delta = (right.timestamp - left.timestamp).total_seconds()
        if delta <= 0:
            continue
        if delta > max_gap_seconds:
            continue
        if not left.valid or not right.valid or left.paused or right.paused:
            continue
        intervals.append((left.timestamp, right.timestamp, float(left.power)))
    return intervals


def _rolling(points: list[_Point], max_gap_seconds: float, window_seconds: float, min_coverage_seconds: float) -> list[RollingWindow]:
    valid_ends = [p for p in points if p.valid]
    intervals = _intervals(points, max_gap_seconds)
    windows: list[RollingWindow] = []
    for end_point in valid_ends:
        end = end_point.timestamp
        start = end - timedelta(seconds=window_seconds)
        if end - valid_ends[0].timestamp < timedelta(seconds=window_seconds):
            continue
        area = 0.0
        coverage = 0.0
        for left, right, power in intervals:
            overlap_start = max(left, start)
            overlap_end = min(right, end)
            if overlap_end > overlap_start:
                seconds = (overlap_end - overlap_start).total_seconds()
                area += power * seconds
                coverage += seconds
        if coverage >= min_coverage_seconds:
            quality = ("complete",) if coverage >= window_seconds else ("partial_coverage",)
            windows.append(RollingWindow(end, area / coverage, coverage, quality))
    return windows


def compute_power_metrics(
    samples: Iterable[Any],
    *,
    ftp_watts: float | None = None,
    ftp_history: Sequence[FTPEntry] | None = None,
    activity_start: datetime | None = None,
    moving_seconds: float | None = None,
    elapsed_seconds: float | None = None,
    max_gap_seconds: float = 5.0,
    max_power_w: float = DEFAULT_MAX_POWER_W,
    window_seconds: float = 30.0,
) -> PowerMetrics:
    points, issues = _points(samples, max_power_w)
    if not points:
        return PowerMetrics(None, None, None, 0.0, 0.0, "moving", ftp_watts, None, 0, 0.0, tuple(sorted(issues | {"no_samples"})))
    intervals = _intervals(points, max_gap_seconds)
    derived_moving = sum((b - a).total_seconds() for a, b, _ in intervals)
    derived_elapsed = (points[-1].timestamp - points[0].timestamp).total_seconds()
    move_s = float(moving_seconds if moving_seconds is not None else derived_moving)
    elapsed_s = float(elapsed_seconds if elapsed_seconds is not None else derived_elapsed)
    if move_s < 0 or elapsed_s < 0:
        raise ValueError("durations must be non-negative")
    if any((right.timestamp - left.timestamp).total_seconds() > max_gap_seconds for left, right in zip(points, points[1:])):
        issues.add("gap")
    windows = _rolling(points, max_gap_seconds, window_seconds, min_coverage_seconds=window_seconds * 2 / 3)
    if windows:
        fourth_sum = 0.0
        weight_sum = 0.0
        for index, window in enumerate(windows):
            if len(windows) == 1:
                weight = 1.0
            elif index + 1 < len(windows):
                weight = max(1e-9, (windows[index + 1].end - window.end).total_seconds())
            else:
                weight = max(1e-9, (window.end - windows[index - 1].end).total_seconds())
            fourth_sum += (window.average_power_w ** 4) * weight
            weight_sum += weight
        npower = (fourth_sum / weight_sum) ** 0.25
    else:
        npower = None
        issues.add("insufficient_window_coverage")
    ftp_version = None
    if ftp_history is not None:
        if activity_start is None:
            raise ValueError("activity_start is required with ftp_history")
        chosen = select_ftp(ftp_history, activity_start)
        ftp_watts, ftp_version = chosen.watts, chosen.version
    if ftp_watts is not None and ftp_watts <= 0:
        raise ValueError("FTP must be positive")
    intensity = npower / ftp_watts if npower is not None and ftp_watts else None
    tss = (move_s / 3600.0) * (intensity ** 2) * 100.0 if intensity is not None else None
    if not windows or any(w.coverage_seconds < window_seconds for w in windows):
        issues.add("partial_coverage")
    coverage_fraction = (sum(w.coverage_seconds for w in windows) / (len(windows) * window_seconds)) if windows else 0.0
    return PowerMetrics(
        normalized_power_w=npower, intensity_factor=intensity, tss=tss,
        moving_seconds=move_s, elapsed_seconds=elapsed_s, duration_mode="moving",
        ftp_watts=ftp_watts, ftp_version=ftp_version, valid_window_count=len(windows),
        coverage_fraction=coverage_fraction, quality=tuple(sorted(issues)),
    )


def _zone(value: str | tzinfo) -> tzinfo:
    if isinstance(value, str):
        try:
            return ZoneInfo(value)
        except Exception as exc:
            raise ValueError(f"invalid local timezone: {value}") from exc
    return value


def _local_date(value: Any, local_zone: tzinfo) -> date:
    if isinstance(value, datetime):
        return _dt(value).astimezone(local_zone).date()
    if isinstance(value, date):
        return value
    raise TypeError("daily load dates must be date or datetime values")


def _coerce_daily_observation(value: Any) -> DailyObservation:
    if isinstance(value, DailyObservation):
        return value
    if isinstance(value, Mapping):
        state = value.get("observation_state", value.get("state", value.get("status")))
        observed_at = value.get("observed_at")
        if state == EXPLICIT_REST_DAY:
            return DailyObservation.rest(observed_at=observed_at)
        if state == MISSING_UNKNOWN:
            return DailyObservation.missing()
        if state == OBSERVATION_COMPLETE:
            return DailyObservation.complete(value.get("tss"), observed_at=observed_at)
        raise ValueError("daily observation mapping needs one of the three states")
    if value is None:
        return DailyObservation.missing()
    # Numeric entries are complete observations. An omitted mapping key is unknown.
    return DailyObservation.complete(float(value))


def _normalize_daily_observations(
    daily_tss: Mapping[Any, Any], local_zone: tzinfo
) -> dict[date, DailyObservation]:
    normalized: dict[date, DailyObservation] = {}
    for raw_day, raw_observation in daily_tss.items():
        day = _local_date(raw_day, local_zone)
        observation = _coerce_daily_observation(raw_observation)
        previous = normalized.get(day)
        if previous is None:
            normalized[day] = observation
            continue
        if previous.state == MISSING_UNKNOWN or observation.state == MISSING_UNKNOWN:
            raise ValueError(f"conflicting observations for {day}")
        if previous.state == EXPLICIT_REST_DAY or observation.state == EXPLICIT_REST_DAY:
            if previous.state != observation.state:
                raise ValueError(f"rest and training conflict for {day}")
            normalized[day] = DailyObservation.rest(
                observed_at=max(previous.observed_at or datetime.min.replace(tzinfo=timezone.utc),
                                observation.observed_at or datetime.min.replace(tzinfo=timezone.utc))
            )
            continue
        observed_times = [x for x in (previous.observed_at, observation.observed_at) if x is not None]
        normalized[day] = DailyObservation.complete(
            float(previous.tss) + float(observation.tss),
            observed_at=max(observed_times) if observed_times else None,
        )
    return normalized


def daily_observations_from_activities(
    activities: Iterable[Mapping[str, Any]],
    *,
    local_timezone: str | tzinfo = "UTC",
) -> dict[date, DailyObservation]:
    """Aggregate synthetic activity TSS by the activity's local calendar date."""
    local_zone = _zone(local_timezone)
    grouped: dict[date, list[tuple[float, datetime]]] = {}
    for activity in activities:
        if activity.get("timestamp") is None or activity.get("tss") is None:
            raise ValueError("activity requires timestamp and tss")
        timestamp = _dt(activity["timestamp"])
        tss = float(activity["tss"])
        if not math.isfinite(tss) or tss < 0:
            raise ValueError("activity TSS must be finite and non-negative")
        grouped.setdefault(timestamp.astimezone(local_zone).date(), []).append((tss, timestamp))
    return {
        day: DailyObservation.complete(sum(tss for tss, _ in entries), observed_at=max(ts for _, ts in entries))
        for day, entries in grouped.items()
    }


def _observation_at_cutoff(
    day: date,
    observation: DailyObservation,
    cutoff: datetime | None,
    local_zone: tzinfo,
) -> tuple[DailyObservation, set[str]]:
    if cutoff is None:
        return observation, set()
    cutoff_utc = _dt(cutoff)
    cutoff_day = cutoff_utc.astimezone(local_zone).date()
    if observation.observed_at is not None and _dt(observation.observed_at) > cutoff_utc:
        return DailyObservation.missing(), {"future_cutoff_excluded"}
    if day > cutoff_day:
        return DailyObservation.missing(), {"future_cutoff_excluded"}
    # A daily training total for the cutoff date is incomplete until that local
    # calendar day is explicitly closed. This prevents same-day future leakage.
    if day == cutoff_day and observation.state == OBSERVATION_COMPLETE:
        return DailyObservation.missing(), {"future_cutoff_excluded"}
    return observation, set()


def daily_training_load(
    daily_tss: Mapping[Any, Any],
    *,
    start_date: date | datetime | None = None,
    end_date: date | datetime | None = None,
    ctl_tau_days: float = 42.0,
    atl_tau_days: float = 7.0,
    warmup_days: int = 0,
    minimum_warmup_days: int | None = None,
    cutoff: datetime | None = None,
    local_timezone: str | tzinfo = "UTC",
) -> list[DailyLoad]:
    """Compute daily CTL/ATL/TSB without treating missing data as rest.

    Numeric mapping values remain backward-compatible complete observations.
    A date absent from the mapping is ``missing_unknown``; callers must use
    ``DailyObservation.rest()`` to assert an observed zero-training day.
    Once an unknown day is encountered, later exact state values are withheld
    because the exponential state cannot be reconstructed from incomplete data.
    """
    if ctl_tau_days <= 0 or atl_tau_days <= 0 or warmup_days < 0:
        raise ValueError("invalid time constants or warmup")
    local_zone = _zone(local_timezone)
    normalized = _normalize_daily_observations(daily_tss, local_zone)
    if not normalized and (start_date is None or end_date is None):
        return []
    start = _local_date(start_date, local_zone) if start_date is not None else min(normalized)
    end = _local_date(end_date, local_zone) if end_date is not None else max(normalized)
    if end < start:
        raise ValueError("invalid dates or time constants")
    required_warmup = minimum_warmup_days if minimum_warmup_days is not None else math.ceil(ctl_tau_days)
    if required_warmup < 0:
        raise ValueError("minimum_warmup_days must be non-negative")
    warmup_untrusted = warmup_days < required_warmup
    ctl = atl = 0.0
    ctl_alpha = 1.0 - math.exp(-1.0 / ctl_tau_days)
    atl_alpha = 1.0 - math.exp(-1.0 / atl_tau_days)
    result: list[DailyLoad] = []
    state_known = True
    cursor = start
    while cursor <= end:
        observation = normalized.get(cursor, DailyObservation.missing())
        observation, cutoff_quality = _observation_at_cutoff(cursor, observation, cutoff, local_zone)
        ctl_morning = ctl if state_known else None
        atl_morning = atl if state_known else None
        tsb_morning = ctl - atl if state_known else None
        quality = {observation.state, *cutoff_quality}
        if warmup_untrusted:
            quality.update({"insufficient_warmup", "untrusted"})
        if not state_known:
            quality.update({"uncertain_state", "metrics_unavailable"})
        if observation.state == MISSING_UNKNOWN:
            state_known = False
            ctl_end = atl_end = tsb_end = None
            quality.update({"uncertain_state", "metrics_unavailable"})
        elif state_known:
            tss = float(observation.tss)
            ctl = ctl * (1.0 - ctl_alpha) + tss * ctl_alpha
            atl = atl * (1.0 - atl_alpha) + tss * atl_alpha
            ctl_end, atl_end, tsb_end = ctl, atl, ctl - atl
        else:
            ctl_end = atl_end = tsb_end = None
        result.append(DailyLoad(
            date=cursor,
            observation_state=observation.state,
            tss=observation.tss,
            ctl_morning=ctl_morning,
            atl_morning=atl_morning,
            tsb_morning=tsb_morning,
            ctl_end=ctl_end,
            atl_end=atl_end,
            tsb_end=tsb_end,
            quality=tuple(sorted(quality)),
        ))
        cursor += timedelta(days=1)
    return result

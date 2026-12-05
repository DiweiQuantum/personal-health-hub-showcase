from __future__ import annotations

import hashlib
import json
import math
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Iterable

DEFAULT_MAX_POWER_W = 2500.0


@dataclass(frozen=True)
class NormalizedEvent:
    event_id: str
    source: str
    type: str
    unit: str
    metric: str
    method: str
    version: str
    timestamp: str
    timezone: str
    quality: tuple[str, ...]
    value: float | None
    metadata: dict[str, Any]
    provenance: dict[str, Any] = field(default_factory=dict)
    presence: bool = True
    coverage: str = "valid"
    activity_id: str | None = None
    source_data_version: str | None = None
    elapsed_s: float | None = None
    moving_s: float | None = None
    timer_paused: bool | None = None

    def __post_init__(self) -> None:
        if not self.event_id or not self.source or not self.metric:
            raise ValueError("event_id, source and metric are required")
        if self.value is not None and not math.isfinite(float(self.value)):
            raise ValueError("event value must be finite")
        datetime.fromisoformat(self.timestamp.replace("Z", "+00:00"))
        if self.source_data_version is not None and not self.source_data_version:
            raise ValueError("source_data_version must be non-empty when provided")

    def as_dict(self) -> dict[str, Any]:
        return {
            "event_id": self.event_id,
            "source": self.source,
            "type": self.type,
            "unit": self.unit,
            "metric": self.metric,
            "method": self.method,
            "version": self.version,
            "timestamp": self.timestamp,
            "timezone": self.timezone,
            "quality": list(self.quality),
            "value": self.value,
            "metadata": dict(self.metadata),
            "provenance": dict(self.provenance),
            "presence": self.presence,
            "coverage": self.coverage,
            "activity_id": self.activity_id,
            "source_data_version": self.source_data_version,
            "elapsed_s": self.elapsed_s,
            "moving_s": self.moving_s,
            "timer_paused": self.timer_paused,
        }


def _timestamp(value: Any) -> str:
    if isinstance(value, datetime):
        parsed = value
    else:
        parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc).isoformat()


def _event_id(
    activity_id: str,
    timestamp: str,
    metric: str,
    value: float | None,
    source_name: str,
    source_data_version: str,
) -> str:
    payload = [source_name, activity_id, source_data_version, timestamp, metric, None if value is None else round(value, 9)]
    return hashlib.sha256(json.dumps(payload, separators=(",", ":"), ensure_ascii=True).encode("utf-8")).hexdigest()


def _opaque_source_ref(value: str | None) -> str:
    raw = "synthetic-source" if value is None else str(value)
    digest = hashlib.sha256(b"phh-source-ref-v1:" + raw.encode("utf-8")).hexdigest()
    return f"sha256:{digest}"


def _first_non_null(record: dict[str, Any], aliases: tuple[str, ...]) -> tuple[Any, bool, bool]:
    seen_key = False
    seen_non_null = False
    for key in aliases:
        if key not in record:
            continue
        seen_key = True
        if record[key] is None:
            continue
        seen_non_null = True
        return record[key], seen_non_null, seen_key
    return None, seen_non_null, seen_key


def normalize_fit_records(
    records: Iterable[dict[str, Any]],
    *,
    activity_id: str,
    source_file: str | None = None,
    source_ref: str | None = None,
    timezone_name: str = "UTC",
    method: str = "garmin-fit-sdk",
    version: str = "21.217.0",
    source_name: str = "garmin_fit",
    max_power_w: float = DEFAULT_MAX_POWER_W,
) -> list[NormalizedEvent]:
    """Normalize FIT power records without copying upstream parser code.

    The raw FIT decoder remains an adapter concern. This function only accepts
    already-decoded records and emits a stable, provenance-carrying event.
    """
    by_id: dict[str, NormalizedEvent] = {}
    duplicate_ids: set[str] = set()
    opaque_ref = _opaque_source_ref(source_ref if source_ref is not None else source_file)
    for record in records:
        if record.get("timestamp") is None:
            continue
        try:
            ts = _timestamp(record["timestamp"])
        except (TypeError, ValueError, OverflowError):
            continue
        raw_value, seen_non_null, _seen_key = _first_non_null(record, ("power", "power_w", "watts"))
        value: float | None
        quality: list[str]
        coverage: str
        if not seen_non_null:
            value, quality, coverage = None, ["missing_power"], "missing"
        else:
            try:
                value = float(raw_value)
            except (TypeError, ValueError, OverflowError):
                value = None
            if value is None or not math.isfinite(value):
                value, quality, coverage = None, ["invalid_power"], "invalid"
            elif value < 0:
                value, quality, coverage = None, ["invalid_power"], "invalid"
            elif value > max_power_w:
                value, quality, coverage = None, ["outlier_power"], "outlier"
            else:
                quality, coverage = ["valid"], "valid"
        event_id = _event_id(activity_id, ts, "power", value, source_name, version)
        event = NormalizedEvent(
            event_id=event_id,
            source=source_name,
            type="sample",
            unit="W",
            metric="power",
            method=method,
            version=version,
            timestamp=ts,
            timezone=timezone_name,
            quality=tuple(quality),
            value=value,
            metadata={"activity_id": activity_id, "source_ref": opaque_ref},
            provenance={
                "source_format": "FIT",
                "decoded_message": "record",
                "decoder": method,
                "source_data_version": version,
            },
            presence=seen_non_null,
            coverage=coverage,
            activity_id=activity_id,
            source_data_version=version,
        )
        if event_id in by_id:
            duplicate_ids.add(event_id)
        else:
            by_id[event_id] = event
    for event_id in duplicate_ids:
        event = by_id[event_id]
        by_id[event_id] = NormalizedEvent(
            event_id=event.event_id, source=event.source, type=event.type,
            unit=event.unit, metric=event.metric, method=event.method,
            version=event.version, timestamp=event.timestamp, timezone=event.timezone,
            quality=tuple((*event.quality, "deduplicated")), value=event.value,
            metadata=event.metadata,
            provenance=event.provenance,
            presence=event.presence,
            coverage=event.coverage,
            activity_id=event.activity_id,
            source_data_version=event.source_data_version,
            elapsed_s=event.elapsed_s,
            moving_s=event.moving_s,
            timer_paused=event.timer_paused,
        )
    return sorted(by_id.values(), key=lambda item: item.timestamp)

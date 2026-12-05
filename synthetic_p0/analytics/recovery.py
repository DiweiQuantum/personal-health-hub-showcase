from __future__ import annotations

import math
from dataclasses import dataclass
from statistics import mean, pstdev
from typing import Any, Iterable


@dataclass(frozen=True)
class RecoveryResult:
    readiness: float | None
    hrv_metric: str
    hrv_source: str
    components: dict[str, float]
    quality: tuple[str, ...]


def _good(samples: Iterable[dict[str, Any]], key: str) -> list[float]:
    values: list[float] = []
    for sample in samples:
        quality = sample.get("quality", "good")
        if quality in {"bad", "invalid", "outlier", False}:
            continue
        try:
            value = float(sample[key])
        except (KeyError, TypeError, ValueError):
            continue
        if math.isfinite(value):
            values.append(value)
    return values


def _z(current: float | None, baseline: list[float], *, higher_is_better: bool = True) -> float | None:
    if current is None or not baseline:
        return None
    spread = pstdev(baseline)
    if spread == 0:
        return 0.0 if current == mean(baseline) else (1.0 if current > mean(baseline) else -1.0) * (1 if higher_is_better else -1)
    score = (current - mean(baseline)) / spread
    return score if higher_is_better else -score


def compute_recovery(
    current_samples: Iterable[dict[str, Any]],
    *,
    baseline_samples: Iterable[dict[str, Any]] | None = None,
    hrv_kind: str,
    minimum_baseline_days: int = 7,
) -> RecoveryResult:
    if hrv_kind == "apple_sdnn":
        metric, source = "SDNN", "apple_healthkit"
    elif hrv_kind == "garmin_rmssd":
        metric, source = "RMSSD", "garmin_connect"
    else:
        raise ValueError("hrv_kind must be apple_sdnn or garmin_rmssd")
    current = list(current_samples)
    baseline = list(baseline_samples or [])
    hrv_base = _good(baseline, "hrv")
    if not current or len(hrv_base) < minimum_baseline_days:
        return RecoveryResult(None, metric, source, {}, ("insufficient", "insufficient_baseline_or_sample"))
    hrv_current = _good(current, "hrv")
    if not hrv_current:
        return RecoveryResult(None, metric, source, {}, ("insufficient_baseline_or_sample", "missing_current_hrv"))
    components: dict[str, float] = {}
    hrv_score = _z(mean(hrv_current), hrv_base)
    if hrv_score is not None:
        components["hrv"] = hrv_score
    for key, name, higher in [("resting_hr", "resting_hr", False), ("sleep_hours", "sleep", True)]:
        current_values = _good(current, key)
        base_values = _good(baseline, key)
        score = _z(mean(current_values), base_values, higher_is_better=higher) if current_values and base_values else None
        if score is not None:
            components[name] = score
    readiness = max(0.0, min(100.0, 50.0 + 10.0 * mean(components.values()))) if components else None
    quality = ["baseline_sufficient", "non_clinical_composite"]
    if len(components) < 3:
        quality.append("partial_components")
    return RecoveryResult(readiness, metric, source, components, tuple(quality))


def experimental_body_battery_proxy(*, hrv_score: float, sleep_score: float, strain_score: float) -> dict[str, Any]:
    """A transparent toy proxy; not Garmin Body Battery and not validated."""
    value = max(0.0, min(100.0, 50.0 + 25.0 * hrv_score + 20.0 * sleep_score - 25.0 * strain_score))
    return {
        "value": value,
        "experimental": True,
        "method": "heuristic_proxy_v1",
        "note": "experimental proxy; not validated and not a clinical or Garmin Body Battery result",
    }

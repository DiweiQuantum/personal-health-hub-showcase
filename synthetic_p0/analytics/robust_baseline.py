from __future__ import annotations

import math
from dataclasses import dataclass
from datetime import date, timedelta
from statistics import median
from typing import Iterable


@dataclass(frozen=True)
class Observation:
    """A sanitized daily observation at the analytics boundary.

    Source, metric, and measurement_context are part of the identity. The
    function intentionally does not infer missing values or combine unlike
    HRV protocols (for example Apple SDNN with Garmin RMSSD).
    """

    metric: str
    day: date
    value: float
    source: str
    measurement_context: str
    coverage_ratio: float
    event_id: str
    quality_flags: tuple[str, ...] = ()


@dataclass(frozen=True)
class Explanation:
    kind: str
    direction: str
    contribution: float
    text: str
    evidence_refs: tuple[str, ...]


@dataclass(frozen=True)
class BaselineSummary:
    metric: str
    source: str
    measurement_context: str
    as_of: date
    status: str
    score: float | None
    anomaly: str | None
    trend: str | None
    robust_z: float | None
    trend_z: float | None
    baseline_median: float | None
    baseline_scale: float | None
    baseline_days: int
    baseline_target_days: int
    baseline_coverage: float
    current_value: float | None
    current_coverage: float
    confidence: float
    confidence_label: str
    quality_flags: tuple[str, ...]
    evidence_refs: tuple[str, ...]
    explanations: tuple[Explanation, ...]
    counterfactual_suggestions: tuple[str, ...]

    def to_dict(self) -> dict[str, object]:
        return {
            "algorithm_version": "robust-personal-baseline-v1",
            "metric": self.metric,
            "source": self.source,
            "measurement_context": self.measurement_context,
            "as_of": self.as_of.isoformat(),
            "status": self.status,
            "provenance": {
                "data_mode": "synthetic_only",
                "source": self.source,
                "metric": self.metric,
                "measurement_context": self.measurement_context,
                "algorithm_version": "robust-personal-baseline-v1",
            },
            "freshness": {
                "latest_observation_age_days": 0 if self.current_value is not None else None,
                "policy": "same-day current observation required for available status",
            },
            "score": self.score,
            "anomaly": self.anomaly,
            "trend": self.trend,
            "robust_z": self.robust_z,
            "trend_z": self.trend_z,
            "baseline": {
                "median": self.baseline_median,
                "scale": self.baseline_scale,
                "days": self.baseline_days,
                "target_days": self.baseline_target_days,
                "coverage": self.baseline_coverage,
            },
            "current": {"value": self.current_value, "coverage": self.current_coverage},
            "confidence": {
                "score": self.confidence,
                "label": self.confidence_label,
                "quality_flags": list(self.quality_flags),
            },
            "evidence": {"refs": list(self.evidence_refs)},
            "explanations": [
                {
                    "kind": item.kind,
                    "direction": item.direction,
                    "contribution": item.contribution,
                    "text": item.text,
                    "evidence_refs": list(item.evidence_refs),
                }
                for item in self.explanations
            ],
            "counterfactual_suggestions": list(self.counterfactual_suggestions),
        }


def _finite(value: object) -> float | None:
    if not isinstance(value, (int, float, str)):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return number if math.isfinite(number) else None


def _clamp(value: float, lower: float = 0.0, upper: float = 1.0) -> float:
    return max(lower, min(upper, value))


def _mad(values: list[float], center: float) -> float:
    return median([abs(value - center) for value in values])


def _robust_scale(values: list[float], center: float) -> float:
    """MAD scale with IQR fallback and an explicit unit-scale floor.

    The floor is deliberately conservative and heuristic. It avoids infinite
    z-scores for a stable synthetic/rounded stream; it is not a physiology
    claim and must be calibrated per metric once user feedback exists.
    """

    mad_scale = 1.4826 * _mad(values, center)
    ordered = sorted(values)
    if len(ordered) >= 4:
        q1 = median(ordered[: len(ordered) // 2])
        upper_start = (len(ordered) + 1) // 2
        q3 = median(ordered[upper_start:])
        iqr_scale = (q3 - q1) / 1.349
    else:
        iqr_scale = 0.0
    return max(mad_scale, iqr_scale, 1.0)


def _label(confidence: float) -> str:
    if confidence >= 0.8:
        return "high"
    if confidence >= 0.55:
        return "medium"
    if confidence > 0.0:
        return "low"
    return "none"


def _daily_medians(observations: Iterable[Observation]) -> dict[date, tuple[float, float, tuple[str, ...]]]:
    grouped: dict[date, list[tuple[float, float, tuple[str, ...]]]] = {}
    for item in observations:
        grouped.setdefault(item.day, []).append((float(item.value), item.coverage_ratio, item.quality_flags))
    result: dict[date, tuple[float, float, tuple[str, ...]]] = {}
    for day, values in grouped.items():
        result[day] = (
            median(value for value, _, _ in values),
            sum(coverage for _, coverage, _ in values) / len(values),
            tuple(sorted({flag for _, _, flags in values for flag in flags})),
        )
    return result


def summarize_metric(
    observations: Iterable[Observation],
    *,
    as_of: date,
    identity: tuple[str, str, str] | None = None,
    baseline_window_days: int = 28,
    baseline_target_days: int = 21,
    minimum_baseline_days: int = 14,
    current_coverage_threshold: float = 0.5,
) -> BaselineSummary:
    """Summarize one exact metric/source/context identity.

    All thresholds are heuristic protocol defaults. The function returns an
    abstention instead of selecting an arbitrary series when mixed identities
    are supplied without an explicit ``identity``.
    """

    if (
        baseline_window_days < 1
        or baseline_target_days < 1
        or minimum_baseline_days < 1
        or baseline_window_days < baseline_target_days
        or minimum_baseline_days > baseline_target_days
        or not math.isfinite(current_coverage_threshold)
        or not 0.0 <= current_coverage_threshold <= 1.0
    ):
        raise ValueError("invalid baseline or coverage configuration")
    items = list(observations)
    if not items:
        metric, source, context = identity or ("unknown", "unknown", "unknown")
        return _abstain(
            metric,
            source,
            context,
            as_of,
            ("no_observations",),
            baseline_target_days=baseline_target_days,
        )

    identities = {(item.metric, item.source, item.measurement_context) for item in items}
    if identity is None:
        if len(identities) != 1:
            return _abstain(
                "unknown",
                "unknown",
                "unknown",
                as_of,
                ("ambiguous_identity",),
                baseline_target_days=baseline_target_days,
            )
        metric, source, context = next(iter(identities))
    else:
        metric, source, context = identity
    quality: set[str] = set()
    eligible: list[Observation] = []
    seen: set[str] = set()
    for item in items:
        if (item.metric, item.source, item.measurement_context) != (metric, source, context):
            quality.add("source_identity_filtered")
            continue
        if item.event_id in seen:
            quality.add("duplicate_event_id")
            continue
        seen.add(item.event_id)
        numeric = _finite(item.value)
        if numeric is None:
            quality.add("invalid_value")
            continue
        coverage = _finite(item.coverage_ratio)
        if coverage is None or not 0.0 <= coverage <= 1.0:
            quality.add("invalid_coverage")
            continue
        eligible.append(
            Observation(
                metric=item.metric,
                day=item.day,
                value=numeric,
                source=item.source,
                measurement_context=item.measurement_context,
                coverage_ratio=coverage,
                event_id=item.event_id,
                quality_flags=item.quality_flags,
            )
        )
    eligible.sort(key=lambda item: (item.day, item.event_id))
    daily = _daily_medians(eligible)
    baseline_start = as_of - timedelta(days=baseline_window_days)
    in_window_days = [day for day in daily if baseline_start <= day <= as_of]
    quality.update(flag for item in eligible if baseline_start <= item.day <= as_of for flag in item.quality_flags)
    if any(daily[day][1] <= 0.0 for day in in_window_days):
        quality.add("zero_baseline_coverage")
    baseline_days = sorted(
        day for day in daily if baseline_start <= day < as_of and daily[day][1] > 0.0
    )
    current = daily.get(as_of)
    baseline_values = [daily[day][0] for day in baseline_days]
    baseline_coverage = sum(daily[day][1] for day in baseline_days) / len(baseline_days) if baseline_days else 0.0
    current_value = current[0] if current else None
    current_coverage = current[1] if current else 0.0
    evidence_refs = tuple(item.event_id for item in eligible if baseline_start <= item.day <= as_of)

    if len(baseline_days) < minimum_baseline_days:
        quality.add("insufficient_baseline_days")
    if current is None:
        quality.add("missing_current_value")
    elif current_coverage < current_coverage_threshold:
        quality.add("current_coverage_below_threshold")

    if len(baseline_days) < minimum_baseline_days or current is None or current_coverage < current_coverage_threshold:
        return _abstain(
            metric,
            source,
            context,
            as_of,
            tuple(sorted(quality)),
            baseline_days=len(baseline_days),
            baseline_target_days=baseline_target_days,
            baseline_coverage=baseline_coverage,
            current_value=current_value,
            current_coverage=current_coverage,
            evidence_refs=evidence_refs,
        )

    assert current_value is not None
    center = median(baseline_values)
    scale = _robust_scale(baseline_values, center)
    try:
        robust_z = (current_value - center) / scale
    except OverflowError:
        robust_z = math.inf if current_value >= center else -math.inf
    if not math.isfinite(robust_z):
        quality.add("non_finite_derived_value")
        return _abstain(
            metric,
            source,
            context,
            as_of,
            tuple(sorted(quality)),
            baseline_days=len(baseline_days),
            baseline_target_days=baseline_target_days,
            baseline_coverage=baseline_coverage,
            current_value=current_value,
            current_coverage=current_coverage,
            evidence_refs=evidence_refs,
        )
    if robust_z >= 3.5:
        anomaly = "high"
    elif robust_z <= -3.5:
        anomaly = "low"
    else:
        anomaly = "none"

    recent_days = baseline_days[-7:]
    earlier_days = baseline_days[:7]
    trend_z: float | None = None
    trend: str | None = None
    if len(recent_days) >= 4 and len(earlier_days) >= 4 and set(recent_days).isdisjoint(earlier_days):
        try:
            trend_z = (median([daily[day][0] for day in recent_days]) - median([daily[day][0] for day in earlier_days])) / scale
        except OverflowError:
            trend_z = math.inf
        if math.isfinite(trend_z):
            if trend_z >= 1.0:
                trend = "rising"
            elif trend_z <= -1.0:
                trend = "falling"
            else:
                trend = "stable"
        else:
            quality.add("non_finite_trend")
            trend_z = None


    # The score is an internal explanatory index, not a medical scale. It is
    # intentionally bounded and based only on deviation from this person.
    score = round(_clamp(50.0 + 10.0 * robust_z, 0.0, 100.0), 1)
    quality_penalty = min(1.0, baseline_coverage)
    baseline_support = min(1.0, len(baseline_days) / baseline_target_days)
    confidence = round(_clamp(baseline_support * quality_penalty * current_coverage), 3)
    if anomaly == "none":
        explanations = ()
    else:
        direction = "above_personal_baseline" if anomaly == "high" else "below_personal_baseline"
        explanations = (
            Explanation(
                kind="robust_deviation",
                direction=direction,
                contribution=round(abs(robust_z), 3),
                text=(
                    f"Current {metric} is {direction.replace('_', ' ')} by a robust z-score of "
                    f"{robust_z:.2f}; baseline uses {len(baseline_days)} same-source days."
                ),
                evidence_refs=evidence_refs,
            ),
        )
    suggestions = (
        "Confirm the next comparable measurement under the same context before treating this as a persistent trend.",
        "Check sensor wear, sampling coverage, sleep/activity timing, and source provenance before interpreting the deviation.",
    )
    return BaselineSummary(
        metric=metric,
        source=source,
        measurement_context=context,
        as_of=as_of,
        status="available",
        score=score,
        anomaly=anomaly,
        trend=trend,
        robust_z=round(robust_z, 3),
        trend_z=None if trend_z is None else round(trend_z, 3),
        baseline_median=round(center, 3),
        baseline_scale=round(scale, 3),
        baseline_days=len(baseline_days),
        baseline_target_days=baseline_target_days,
        baseline_coverage=round(baseline_coverage, 3),
        current_value=round(current_value, 3),
        current_coverage=round(current_coverage, 3),
        confidence=confidence,
        confidence_label=_label(confidence),
        quality_flags=tuple(sorted(quality)),
        evidence_refs=evidence_refs,
        explanations=explanations,
        counterfactual_suggestions=suggestions,
    )


def _abstain(
    metric: str,
    source: str,
    context: str,
    as_of: date,
    quality: tuple[str, ...],
    *,
    baseline_days: int = 0,
    baseline_target_days: int = 21,
    baseline_coverage: float = 0.0,
    current_value: float | None = None,
    current_coverage: float = 0.0,
    evidence_refs: tuple[str, ...] = (),
) -> BaselineSummary:
    return BaselineSummary(
        metric=metric,
        source=source,
        measurement_context=context,
        as_of=as_of,
        status="abstain",
        score=None,
        anomaly=None,
        trend=None,
        robust_z=None,
        trend_z=None,
        baseline_median=None,
        baseline_scale=None,
        baseline_days=baseline_days,
        baseline_target_days=baseline_target_days,
        baseline_coverage=round(baseline_coverage, 3),
        current_value=None if current_value is None else round(current_value, 3),
        current_coverage=round(current_coverage, 3),
        confidence=0.0,
        confidence_label="none",
        quality_flags=quality,
        evidence_refs=evidence_refs,
        explanations=(),
        counterfactual_suggestions=("Collect more same-source, same-context observations before calculating a personal baseline.",),
    )

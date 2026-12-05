"""Versioned v1 analytics response builders over synthetic fixtures."""

from __future__ import annotations

import math
from collections.abc import Iterable
from statistics import mean

from .fixtures import FIXTURE_VERSION, SyntheticFixture, get_fixture
from .load import DailyLoad, daily_training_load
from .recovery import RecoveryResult, compute_recovery

ANALYTICS_VERSION = "recovery-readiness-v1"
CONTRACT_VERSION = "ios-analytics-contract-v1"


def _contract_metadata(endpoint: str, fixture: SyntheticFixture) -> dict[str, object]:
    baseline = fixture.recovery_baseline
    return {
        "contract_version": CONTRACT_VERSION,
        "endpoint": endpoint,
        "as_of": "2026-01-15T00:00:00Z",
        "timezone": "UTC",
        "provenance": {"data_origin": "synthetic", "generator": "phh_analytics.fixtures", "fixture_version": FIXTURE_VERSION},
        "windows": {
            "trend_start_date": "2026-01-01", "trend_end_date": "2026-01-14",
            "baseline_start_date": baseline[0]["date"].isoformat() if baseline else None,
            "baseline_end_date": baseline[-1]["date"].isoformat() if baseline else None,
            "current_date": "2026-01-15", "date_timezone": "UTC",
        },
    }


def _bounded_score(value: float) -> float:
    return round(max(0.0, min(100.0, value)), 1)


def _confidence_label(score: float) -> str:
    if score >= 0.9:
        return "high"
    if score >= 0.6:
        return "medium"
    return "low"


def _daily_point(point: DailyLoad, index: int) -> dict[str, object]:
    exact = point.ctl_end is not None and "uncertain_state" not in point.quality
    reasons: list[str] = []
    if point.observation_state == "missing_unknown":
        reasons.append("missing_unknown")
    if "uncertain_state" in point.quality:
        reasons.append("uncertain_state")
    if "insufficient_warmup" in point.quality:
        reasons.append("insufficient_warmup")
    confidence_score = 1.0 if exact else 0.0
    return {
        "index": index,
        "date": point.date.isoformat(),
        "status": "available" if exact else "unavailable",
        "observation_state": point.observation_state,
        "tss": point.tss,
        "ctl_morning": point.ctl_morning,
        "atl_morning": point.atl_morning,
        "tsb_morning": point.tsb_morning,
        "ctl_end": point.ctl_end,
        "atl_end": point.atl_end,
        "tsb_end": point.tsb_end,
        "quality": list(point.quality),
        "confidence": {
            "score": confidence_score,
            "label": _confidence_label(confidence_score),
            "reasons": reasons or ["complete_observation_and_reconstructable_state"],
        },
    }


def build_trends(fixture_name: str = "complete") -> dict[str, object]:
    fixture = get_fixture(fixture_name)
    start = min(fixture.daily_observations) if fixture.daily_observations else None
    end = max(fixture.daily_observations) if fixture.daily_observations else None
    if start is None or end is None:
        raise ValueError("synthetic fixture has no trend dates")
    daily = daily_training_load(
        fixture.daily_observations,
        start_date=start,
        end_date=end,
        warmup_days=42,
    )
    points = [_daily_point(point, index) for index, point in enumerate(daily)]
    score = round(mean(float(point["confidence"]["score"]) for point in points), 3)
    reasons = sorted({reason for point in points for reason in point["confidence"]["reasons"] if reason != "complete_observation_and_reconstructable_state"})
    return {
        **_contract_metadata("trends", fixture),
        "status": "available" if all(p["status"] == "available" for p in points) else "partial",
        "analytics_version": ANALYTICS_VERSION,
        "fixture_version": FIXTURE_VERSION,
        "data_mode": "synthetic_only",
        "fixture": fixture.name,
        "metric_definition": {
            "name": "training_load_trend",
            "version": "ctl-atl-tsb-exponential-v1",
            "formula": "CTL_t=CTL_(t-1)*(1-alpha_ctl)+TSS_t*alpha_ctl; ATL uses the same rule",
            "parameters": {"ctl_tau_days": 42.0, "atl_tau_days": 7.0, "warmup_days": 42},
            "missing_semantics": "missing_unknown is never converted to zero; later state is withheld",
        },
        "confidence": {
            "score": score,
            "label": _confidence_label(score),
            "formula": "mean(point confidence; exact state=1, unknown or withheld state=0)",
            "reasons": reasons or ["all_points_exact_and_reconstructable"],
        },
        "points": points,
    }


def _valid_values(samples: Iterable[dict[str, object]], key: str) -> list[float]:
    values: list[float] = []
    for sample in samples:
        value = sample.get(key)
        if value is None:
            continue
        try:
            numeric = float(value)
        except (TypeError, ValueError):
            continue
        if math.isfinite(numeric):
            values.append(numeric)
    return values


def _recovery_confidence(result: RecoveryResult, fixture: SyntheticFixture, minimum_baseline_days: int = 7) -> dict[str, object]:
    baseline_hrv = len(_valid_values(fixture.recovery_baseline, "hrv"))
    current_hrv = len(_valid_values(fixture.recovery_current, "hrv"))
    component_fraction = len(result.components) / 3.0
    baseline_fraction = min(1.0, baseline_hrv / float(minimum_baseline_days))
    current_fraction = 1.0 if current_hrv else 0.0
    score = round(baseline_fraction * current_fraction * (0.5 + 0.5 * component_fraction), 3)
    if result.readiness is None:
        score = 0.0
    reasons = list(result.quality)
    if baseline_hrv < minimum_baseline_days:
        reasons.append("baseline_days_below_minimum")
    if not current_hrv:
        reasons.append("current_hrv_missing")
    if len(result.components) < 3 and result.readiness is not None:
        reasons.append("partial_components")
    return {
        "score": score,
        "label": _confidence_label(score),
        "formula": "baseline_fraction * current_hrv_present * (0.5 + 0.5 * component_fraction)",
        "inputs": {
            "baseline_hrv_days": baseline_hrv,
            "minimum_baseline_days": minimum_baseline_days,
            "current_hrv_samples": current_hrv,
            "components_present": len(result.components),
            "components_expected": 3,
        },
        "reasons": sorted(set(reasons)),
    }


def build_recovery(fixture_name: str = "complete", *, hrv_kind: str = "garmin_rmssd") -> dict[str, object]:
    fixture = get_fixture(fixture_name)
    result = compute_recovery(
        fixture.recovery_current,
        baseline_samples=fixture.recovery_baseline,
        hrv_kind=hrv_kind,
    )
    confidence = _recovery_confidence(result, fixture)
    return {
        **_contract_metadata("recovery", fixture),
        "status": "available" if result.readiness is not None else "unavailable",
        "analytics_version": ANALYTICS_VERSION,
        "fixture_version": FIXTURE_VERSION,
        "data_mode": "synthetic_only",
        "fixture": fixture.name,
        "hrv": {"metric": result.hrv_metric, "source": result.hrv_source},
        "score": None if result.readiness is None else round(result.readiness, 1),
        "components": {name: round(value, 6) for name, value in result.components.items()},
        "quality": list(result.quality),
        "confidence": confidence,
        "scoring": {
            "formula": "50 + 10 * mean(component_z_scores), clamped to [0, 100]",
            "component_direction": {"hrv": "higher_is_better", "resting_hr": "lower_is_better", "sleep": "higher_is_better"},
            "baseline_requirement": "at least 7 valid HRV baseline days",
            "interpretation": "non-clinical composite; not a diagnosis or validated clinical score",
        },
    }


def build_readiness(fixture_name: str = "complete", *, hrv_kind: str = "garmin_rmssd") -> dict[str, object]:
    recovery = build_recovery(fixture_name, hrv_kind=hrv_kind)
    trends = build_trends(fixture_name)
    latest = trends["points"][-1]
    tsb = latest["tsb_end"]
    load_score = None if tsb is None else _bounded_score(50.0 + 2.0 * float(tsb))
    recovery_score = recovery["score"]
    inputs = {"recovery_score": recovery_score, "load_balance_score": load_score, "latest_tsb_end": tsb}
    score = None if recovery_score is None or load_score is None else round(mean((float(recovery_score), load_score)), 1)
    recovery_confidence = float(recovery["confidence"]["score"])
    trend_confidence = float(trends["confidence"]["score"])
    confidence_score = 0.0 if score is None else round(min(recovery_confidence, trend_confidence), 3)
    reasons = list(recovery["confidence"]["reasons"])
    reasons.extend(trends["confidence"]["reasons"])
    return {
        **_contract_metadata("readiness", get_fixture(fixture_name)),
        "status": "available" if score is not None else "unavailable",
        "hrv": recovery["hrv"],
        "analytics_version": ANALYTICS_VERSION,
        "fixture_version": FIXTURE_VERSION,
        "data_mode": "synthetic_only",
        "fixture": fixture_name,
        "score": score,
        "inputs": inputs,
        "quality": sorted(set(recovery["quality"] + trends["confidence"]["reasons"])),
        "confidence": {
            "score": confidence_score,
            "label": _confidence_label(confidence_score),
            "formula": "min(recovery confidence, trend confidence) when both inputs exist",
            "reasons": sorted(set(reasons)),
        },
        "scoring": {
            "formula": "load_balance_score=clamp(50 + 2 * latest_tsb_end); readiness=mean(recovery_score, load_balance_score) when both are available",
            "interpretation": "transparent synthetic heuristic; not a medical or validated readiness assessment",
        },
    }

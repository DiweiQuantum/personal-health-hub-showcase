"""Read-only candidate routes over fixtures and one synthetic Outbox projection."""

from __future__ import annotations

from collections.abc import Callable
from datetime import timedelta
import json
from pathlib import Path

from fastapi import Depends, FastAPI, HTTPException, Request, Response
from jsonschema import Draft202012Validator, FormatChecker

from ..projection import AS_OF, STORED_IDENTITY
from .analytics_api import ANALYTICS_VERSION as V1_ANALYTICS_VERSION
from .analytics_api import build_readiness, build_recovery, build_trends
from .fixtures import FIXTURE_VERSION, fixture_catalog
from .robust_baseline import Observation, summarize_metric


V2_ANALYTICS_VERSION = "robust-personal-baseline-v1"
V2_CONTRACT_VERSION = "ios-analytics-contract-v2"
V2_AS_OF = AS_OF.isoformat().replace("+00:00", "Z")
V2_AS_OF_DATE = AS_OF.date()
CONTRACTS = Path(__file__).resolve().parents[1] / "contracts"
V2_SCHEMA_PATH = CONTRACTS / "ios-analytics-v2/robust-v2.schema.json"
V2_VALIDATOR = Draft202012Validator(
    json.loads(V2_SCHEMA_PATH.read_text(encoding="utf-8")),
    format_checker=FormatChecker(),
)

IDENTITIES = {
    "apple_sdnn": ("SDNN", "apple_healthkit"),
    "garmin_rmssd": ("RMSSD", "garmin_connect"),
}
V2_FIXTURES = {"complete", "insufficient_baseline", "stale_current", "future_only"}
V1_FIXTURES = {item["name"] for item in fixture_catalog()}


def _strict_query(request: Request, allowed: set[str]) -> dict[str, str]:
    raw = request.scope["query_string"]
    if raw and any(not component for component in raw.split(b"&")):
        raise HTTPException(status_code=400, detail="unsupported or invalid query parameter")
    pairs = list(request.query_params.multi_items())
    if any(key not in allowed or not value for key, value in pairs):
        raise HTTPException(status_code=400, detail="unsupported or invalid query parameter")
    values: dict[str, str] = {}
    for key, value in pairs:
        if key in values:
            raise HTTPException(status_code=400, detail="duplicate query parameter")
        values[key] = value
    return values


def _v2_observations(metric: str, source: str, context: str, fixture: str) -> tuple[Observation, ...]:
    if fixture not in V2_FIXTURES:
        raise HTTPException(status_code=400, detail="unknown synthetic fixture")
    baseline_count = 21 if fixture in {"complete", "stale_current"} else 3 if fixture == "insufficient_baseline" else 0
    baseline_start = V2_AS_OF_DATE - timedelta(days=28)
    observations: list[Observation] = []
    for index in range(baseline_count):
        day = baseline_start + timedelta(days=index)
        observations.append(
            Observation(
                metric=metric,
                day=day,
                value=50.0 + float(index % 3),
                source=source,
                measurement_context=context,
                coverage_ratio=1.0,
                event_id=f"synthetic:{source}:baseline:{day.isoformat()}",
            )
        )
    if fixture == "complete":
        observations.append(
            Observation(
                metric=metric,
                day=V2_AS_OF_DATE,
                value=90.0,
                source=source,
                measurement_context=context,
                coverage_ratio=0.9,
                event_id=f"synthetic:{source}:current:{V2_AS_OF_DATE.isoformat()}",
            )
        )
    elif fixture == "future_only":
        future_day = V2_AS_OF_DATE + timedelta(days=1)
        observations.append(
            Observation(
                metric=metric,
                day=future_day,
                value=90.0,
                source=source,
                measurement_context=context,
                coverage_ratio=0.9,
                event_id=f"synthetic:{source}:future:{future_day.isoformat()}",
            )
        )
    return tuple(observations)


def _v2_response(
    observations: tuple[Observation, ...], identity: tuple[str, str, str], *, future: bool = False,
) -> dict[str, object]:
    metric, source, context = identity
    summary = summarize_metric(observations, as_of=V2_AS_OF_DATE, identity=identity)
    past_days = [item.day for item in observations if item.day <= V2_AS_OF_DATE]
    latest_age = None if not past_days else (V2_AS_OF_DATE - max(past_days)).days
    quality = set(summary.quality_flags)
    if future or any(item.day > V2_AS_OF_DATE for item in observations):
        quality.add("future_timestamp")
    if latest_age is not None and latest_age > 0:
        quality.add("stale_current_timestamp")
    available = summary.status == "available" and latest_age == 0 and not (quality & {"future_timestamp", "stale_current_timestamp"})
    if not available:
        quality.add("missing_current_value" if latest_age is None else "insufficient_baseline_days" if summary.baseline_days < 14 else "missing_current_value")
    response: dict[str, object] = {
        "contract_version": V2_CONTRACT_VERSION,
        "analytics_version": V2_ANALYTICS_VERSION,
        "endpoint": "robust_baseline",
        "data_mode": "synthetic_only",
        "as_of": V2_AS_OF,
        "timezone": "UTC",
        "windows": {
            "baseline_start_date": (V2_AS_OF_DATE - timedelta(days=28)).isoformat(),
            "baseline_end_date": (V2_AS_OF_DATE - timedelta(days=1)).isoformat(),
            "current_date": V2_AS_OF_DATE.isoformat(),
            "date_timezone": "UTC",
        },
        "provenance": {
            "data_origin": "synthetic",
            "generator": "phh_analytics.baseline_adapter",
        },
        "metric_identity": {
            "metric": metric,
            "source": source,
            "measurement_context": context,
            "unit": "ms",
        },
        "status": "available" if available else "unavailable",
        "score": summary.score if available else None,
        "anomaly": summary.anomaly if available else None,
        "trend": summary.trend if available else None,
        "baseline": {
            "days": summary.baseline_days,
            "coverage": summary.baseline_coverage,
            "target_days": 21,
            "minimum_days": 14,
        },
        "current_coverage": summary.current_coverage if available else 0.0,
        "latest_observation_age_days": latest_age,
        "confidence": {
            "score": summary.confidence if available else 0.0,
            "label": summary.confidence_label if available else "low",
        },
        "quality": sorted(quality),
    }
    if not V2_VALIDATOR.is_valid(response):
        raise RuntimeError("internal v2 response violates schema")
    return response


def register_analytics(
    app: FastAPI, *, authorize: Callable[..., None],
    read_outbox: Callable[[], tuple[tuple[Observation, ...], bool]],
) -> None:
    """Mount reads on the same test app as ingestion, without a listener."""
    access = [Depends(authorize)]

    def tag(response: Response, source: str = "synthetic_fixture") -> None:
        response.headers["X-PHH-Analytics-Input"] = source
        response.headers["Cache-Control"] = "no-store"

    def v1_args(request: Request, *, with_hrv: bool = False) -> tuple[str, str]:
        query = _strict_query(request, {"fixture", "hrv_kind"} if with_hrv else {"fixture"})
        fixture, hrv_kind = query.get("fixture", "complete"), query.get("hrv_kind", "garmin_rmssd")
        if fixture not in V1_FIXTURES or hrv_kind not in IDENTITIES:
            raise HTTPException(status_code=400, detail="unsupported synthetic analytics input")
        return fixture, hrv_kind

    @app.get("/healthz")
    def healthz() -> dict[str, str]:
        return {"status": "ok", "data_mode": "synthetic_only", "analytics_version": V1_ANALYTICS_VERSION}

    @app.get("/v1/analytics/fixtures", dependencies=access)
    def v1_fixtures(request: Request, response: Response) -> dict[str, object]:
        _strict_query(request, set())
        tag(response)
        return {"data_mode": "synthetic_only", "fixture_version": FIXTURE_VERSION, "items": fixture_catalog()}

    @app.get("/v1/analytics/trends", dependencies=access)
    def v1_trends(request: Request, response: Response) -> dict[str, object]:
        fixture, _ = v1_args(request)
        tag(response)
        return build_trends(fixture)

    @app.get("/v1/analytics/recovery", dependencies=access)
    def v1_recovery(request: Request, response: Response) -> dict[str, object]:
        fixture, hrv_kind = v1_args(request, with_hrv=True)
        tag(response)
        return build_recovery(fixture, hrv_kind=hrv_kind)

    @app.get("/v1/analytics/readiness", dependencies=access)
    def v1_readiness(request: Request, response: Response) -> dict[str, object]:
        fixture, hrv_kind = v1_args(request, with_hrv=True)
        tag(response)
        return build_readiness(fixture, hrv_kind=hrv_kind)

    @app.get("/v2/analytics/robust_baseline", dependencies=access)
    def v2_robust_baseline(request: Request, response: Response) -> dict[str, object]:
        query = _strict_query(request, {"fixture", "metric", "measurement_context", "input"})
        metric_alias = query.get("metric", "apple_sdnn")
        context = query.get("measurement_context", "night_rest")
        if metric_alias not in IDENTITIES or context not in {"night_rest", "spot_check"}:
            raise HTTPException(status_code=400, detail="unsupported metric identity")
        metric, source = IDENTITIES[metric_alias]
        identity = (metric, source, context)
        if "input" in query:
            if query["input"] != "outbox" or "fixture" in query:
                raise HTTPException(status_code=400, detail="unsupported analytics input selection")
            if identity != STORED_IDENTITY:
                raise HTTPException(status_code=400, detail="unsupported Outbox metric identity")
            observations, future = read_outbox()
            tag(response, "synthetic_outbox")
            return _v2_response(observations, identity, future=future)
        tag(response)
        return _v2_response(_v2_observations(metric, source, context, query.get("fixture", "complete")), identity)

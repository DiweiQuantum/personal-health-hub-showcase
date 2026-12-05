from __future__ import annotations

from copy import deepcopy
import json
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient
from jsonschema import Draft202012Validator, FormatChecker

from synthetic_p0.app import create_candidate

ROOT = Path(__file__).resolve().parents[1] / "synthetic_p0"


V1_SCHEMA = ROOT / "contracts/ios-analytics-v1/response.schema.json"
V2_SCHEMA = ROOT / "contracts/ios-analytics-v2/robust-v2.schema.json"


@pytest.fixture(scope="module")
def client() -> TestClient:
    token = "test-only-phh-synthetic"
    with create_candidate(expected_token=token) as app, TestClient(app, headers={"X-HealthKit-Token": token}) as client:
        yield client


def _validator(path: Path) -> Draft202012Validator:
    schema = json.loads(path.read_text(encoding="utf-8"))
    Draft202012Validator.check_schema(schema)
    return Draft202012Validator(schema, format_checker=FormatChecker())


def _schema_errors(path: Path, payload: dict[str, Any]) -> list[str]:
    validator = _validator(path)
    return sorted(error.message for error in validator.iter_errors(payload))


def _confidence_semantic_errors(payload: dict[str, Any]) -> list[str]:
    confidence = payload["confidence"]
    score = confidence["score"]
    expected = "high" if score >= 0.9 else "medium" if score >= 0.6 else "low"
    errors: list[str] = []
    if confidence["label"] != expected:
        errors.append("confidence label does not match confidence score")
    return errors


def test_v1_recovery_and_readiness_versions_reject_cross_version_envelopes(client: TestClient) -> None:
    validator = _validator(V1_SCHEMA)
    for endpoint in ("recovery", "readiness"):
        response = client.get(f"/v1/analytics/{endpoint}", params={"hrv_kind": "apple_sdnn"})
        assert response.status_code == 200, response.text
        payload = response.json()
        validator.validate(payload)
        assert payload["contract_version"] == "ios-analytics-contract-v1"
        assert payload["analytics_version"] == "recovery-readiness-v1"
        assert payload["endpoint"] == endpoint
        assert payload["hrv"] == {"metric": "SDNN", "source": "apple_healthkit"}
        assert _confidence_semantic_errors(payload) == []

        cross_version = deepcopy(payload)
        cross_version["analytics_version"] = "robust-personal-baseline-v1"
        assert _schema_errors(V1_SCHEMA, cross_version)


def test_v2_stale_envelope_rejects_available_status_and_scoring(client: TestClient) -> None:
    response = client.get(
        "/v2/analytics/robust_baseline",
        params={"fixture": "stale_current", "metric": "apple_sdnn"},
    )
    assert response.status_code == 200, response.text
    payload = response.json()
    _validator(V2_SCHEMA).validate(payload)
    assert payload["status"] == "unavailable"
    assert payload["score"] is None
    assert payload["anomaly"] is None
    assert payload["trend"] is None
    assert payload["latest_observation_age_days"] >= 1
    assert payload["current_coverage"] == 0
    assert _confidence_semantic_errors(payload) == []

    stale_as_available = deepcopy(payload)
    stale_as_available.update(
        status="available",
        score=50.0,
        anomaly="none",
        trend="stable",
        current_coverage=0.9,
    )
    assert _schema_errors(V2_SCHEMA, stale_as_available)


def test_v1_and_v2_invalid_confidence_is_rejected(client: TestClient) -> None:
    cases = (
        ("/v1/analytics/recovery", {"hrv_kind": "garmin_rmssd"}, V1_SCHEMA),
        ("/v2/analytics/robust_baseline", {"metric": "garmin_rmssd"}, V2_SCHEMA),
    )
    for path, params, schema in cases:
        response = client.get(path, params=params)
        assert response.status_code == 200, response.text
        payload = response.json()
        _validator(schema).validate(payload)

        out_of_range = deepcopy(payload)
        out_of_range["confidence"]["score"] = 1.01
        assert _schema_errors(schema, out_of_range)

        inconsistent_label = deepcopy(payload)
        inconsistent_label["confidence"].update(score=0.91, label="low")
        _validator(schema).validate(inconsistent_label)
        assert _confidence_semantic_errors(inconsistent_label) == [
            "confidence label does not match confidence score"
        ]


def test_v2_source_identity_mismatch_is_rejected(client: TestClient) -> None:
    response = client.get(
        "/v2/analytics/robust_baseline",
        params={"metric": "apple_sdnn", "measurement_context": "night_rest"},
    )
    assert response.status_code == 200, response.text
    payload = response.json()
    _validator(V2_SCHEMA).validate(payload)
    assert payload["metric_identity"] == {
        "metric": "SDNN",
        "source": "apple_healthkit",
        "measurement_context": "night_rest",
        "unit": "ms",
    }

    mismatched_source = deepcopy(payload)
    mismatched_source["metric_identity"]["source"] = "garmin_connect"
    assert _schema_errors(V2_SCHEMA, mismatched_source)

from __future__ import annotations

import json
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from jsonschema import Draft202012Validator, FormatChecker

from synthetic_p0.app import create_candidate

ROOT = Path(__file__).resolve().parents[1] / "synthetic_p0"


V1_CONTRACT = ROOT / "contracts" / "ios-analytics-v1" / "response.schema.json"
V2_CONTRACT = ROOT / "contracts" / "ios-analytics-v2" / "robust-v2.schema.json"
V1_CASES = ("complete", "missing_day", "missing_baseline", "missing_current")
V1_HRV_KINDS = ("garmin_rmssd", "apple_sdnn")


@pytest.fixture(scope="module")
def client() -> TestClient:
    token = "test-only-phh-synthetic"
    with create_candidate(expected_token=token) as app, TestClient(app, headers={"X-HealthKit-Token": token}) as client:
        yield client


def _validator(path: Path) -> Draft202012Validator:
    schema = json.loads(path.read_text(encoding="utf-8"))
    Draft202012Validator.check_schema(schema)
    return Draft202012Validator(schema, format_checker=FormatChecker())


def test_fastapi_v1_routes_preserve_all_synthetic_contract_snapshots(client: TestClient) -> None:
    validator = _validator(V1_CONTRACT)
    count = 0
    for endpoint in ("trends", "recovery", "readiness"):
        for case in V1_CASES:
            kinds = ("none",) if endpoint == "trends" else V1_HRV_KINDS
            for hrv_kind in kinds:
                params = {"fixture": case}
                if hrv_kind != "none":
                    params["hrv_kind"] = hrv_kind
                response = client.get(f"/v1/analytics/{endpoint}", params=params)
                assert response.status_code == 200, response.text
                actual = response.json()
                expected = json.loads(
                    (ROOT / "contracts/ios-analytics-v1/fixtures" / f"{endpoint}__{case}__{hrv_kind}.json").read_text(
                        encoding="utf-8"
                    )
                )
                validator.validate(actual)
                assert actual == expected
                assert actual["contract_version"] == "ios-analytics-contract-v1"
                assert actual["data_mode"] == "synthetic_only"
                count += 1
    assert count == 20


def test_fastapi_v2_robust_baseline_is_distinct_from_readiness(client: TestClient) -> None:
    validator = _validator(V2_CONTRACT)
    for metric in ("apple_sdnn", "garmin_rmssd"):
        response = client.get("/v2/analytics/robust_baseline", params={"metric": metric})
        assert response.status_code == 200, response.text
        result = response.json()
        validator.validate(result)
        assert result["contract_version"] == "ios-analytics-contract-v2"
        assert result["endpoint"] == "robust_baseline"
        assert result["analytics_version"] == "robust-personal-baseline-v1"
        assert result["status"] == "available"
        assert isinstance(result["score"], (int, float))
        assert "readiness" not in result
        assert result["metric_identity"]["metric"] == ("SDNN" if metric == "apple_sdnn" else "RMSSD")
        assert result["metric_identity"]["source"] == ("apple_healthkit" if metric == "apple_sdnn" else "garmin_connect")
        assert result["provenance"]["data_origin"] == "synthetic"


def test_fastapi_v2_stale_current_fails_closed(client: TestClient) -> None:
    validator = _validator(V2_CONTRACT)
    response = client.get(
        "/v2/analytics/robust_baseline",
        params={"fixture": "stale_current", "metric": "apple_sdnn"},
    )
    assert response.status_code == 200, response.text
    result = response.json()
    validator.validate(result)
    assert result["status"] == "unavailable"
    assert result["score"] is None
    assert result["anomaly"] is None
    assert result["trend"] is None
    assert result["latest_observation_age_days"] >= 1
    assert result["current_coverage"] == 0
    assert "stale_current_timestamp" in result["quality"]
    assert "readiness" not in result


def test_fastapi_v2_future_observation_is_not_current(client: TestClient) -> None:
    validator = _validator(V2_CONTRACT)
    response = client.get(
        "/v2/analytics/robust_baseline",
        params={"fixture": "future_only", "metric": "garmin_rmssd"},
    )
    assert response.status_code == 200, response.text
    result = response.json()
    validator.validate(result)
    assert result["status"] == "unavailable"
    assert result["score"] is None
    assert result["latest_observation_age_days"] is None
    assert result["current_coverage"] == 0
    assert "future_timestamp" in result["quality"]
    assert "readiness" not in result


def test_fastapi_v2_identity_and_query_boundaries_fail_closed(client: TestClient) -> None:
    response = client.get(
        "/v2/analytics/robust_baseline",
        params={"metric": "apple_sdnn", "measurement_context": "unsupported"},
    )
    assert response.status_code == 400
    response = client.get(
        "/v2/analytics/robust_baseline?metric=apple_sdnn&metric=garmin_rmssd",
    )
    assert response.status_code == 400
    response = client.get(
        "/v1/analytics/readiness?fixture=complete&hrv_kind=apple_sdnn&unexpected=1",
    )
    assert response.status_code == 400


def test_fastapi_contract_app_is_read_only_and_synthetic_only(client: TestClient) -> None:
    assert client.get("/healthz").json() == {
        "status": "ok",
        "data_mode": "synthetic_only",
        "analytics_version": "recovery-readiness-v1",
    }
    assert client.post("/v1/analytics/readiness").status_code == 405
    assert client.post("/v2/analytics/robust_baseline").status_code == 405

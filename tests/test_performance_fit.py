from datetime import date, timedelta
import json
import math

import pytest

from app.hubanalytics.performance_fit import _impulse_features, fit_banister, power_curve_points


D0 = date(2025, 1, 1)


def synthetic_case():
    loads = {D0 + timedelta(days=i): (30.0 if i % 7 == 0 else 0.0) for i in range(100)}

    def response(day):
        impulse = sum(
            load * (2.5 * math.exp(-(day - source).days / 70.0) - math.exp(-(day - source).days / 14.0))
            for source, load in loads.items() if source < day
        )
        return 100.0 + 1.8 * impulse

    points = [(D0 + timedelta(days=i), response(D0 + timedelta(days=i))) for i in range(20, 100)]
    return loads, points


def test_individual_banister_beats_42_7_on_chronological_holdout():
    loads, points = synthetic_case()
    result = fit_banister(loads, points)

    assert result["evidence_level"] == "custom_unvalidated"
    assert result["selected"] == "individual"
    assert result["accepted"] is True
    assert result["parameters"]["tau1_days"] > result["parameters"]["tau2_days"] > 0
    assert result["parameters"]["k1"] > 0 and result["parameters"]["k2"] > 0
    assert result["metrics"]["test_n"] > 0
    assert result["metrics"]["improvement"] > 0


def test_same_day_impulse_is_not_used_and_small_samples_fall_back():
    loads = {D0: 100.0}
    # A point on D0 sees no same-day impulse, while D0+1 sees D0.
    assert _impulse_features(loads, D0, 42.0, 7.0) == (0.0, 0.0)
    assert _impulse_features(loads, D0 + timedelta(days=1), 42.0, 7.0)[0] > 0
    result = fit_banister(loads, [])
    assert result["selected"] == "baseline_42_7"
    assert result["reason"] == "insufficient_performance_points"

    points = [(D0 + timedelta(days=i), 50.0 + i) for i in range(14)]
    result = fit_banister({D0 + timedelta(days=i): 100.0 for i in range(14)}, points)
    assert result["selected"] == "baseline_42_7"
    assert result["accepted"] is False
    assert result["metrics"]["train_n"] == 0


def test_power_adapter_uses_one_fixed_duration_and_one_point_per_row():
    rows = [
        {"date_local": "2025-01-03", "mmp_json": json.dumps({"300": 250, "1200": 200})},
        {"date_local": date(2025, 1, 2), "mmp_json": {"300": 240, "1200": 190}},
    ]
    assert power_curve_points(rows, 300) == [(date(2025, 1, 2), 240.0), (date(2025, 1, 3), 250.0)]
    with pytest.raises(ValueError):
        power_curve_points(rows, 600)

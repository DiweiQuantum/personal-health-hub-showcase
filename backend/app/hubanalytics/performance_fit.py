"""Offline individual Banister-model fitting (algorithm #4).

This module is deliberately a candidate calculator: it does not read or write the
production database and its results are marked ``custom_unvalidated``.
"""
from __future__ import annotations

import math
from datetime import date
from typing import Iterable, Mapping

EVIDENCE_LEVEL = "custom_unvalidated"
ALGORITHM = "banister-individual-v1"
BASELINE_TAU1, BASELINE_TAU2 = 42.0, 7.0
# Conservative bounds keep a small personal data set from producing implausible poles.
TAU1_BOUNDS = (14.0, 120.0)
TAU2_BOUNDS = (3.0, 42.0)


def _impulse_features(daily_tss: Mapping[date, float], target: date, tau1: float, tau2: float) -> tuple[float, float]:
    """Return fitness/fatigue impulse responses using *strictly prior* days."""
    fitness = fatigue = 0.0
    for day, value in daily_tss.items():
        if day >= target:
            continue
        load = float(value)
        age = (target - day).days
        fitness += load * math.exp(-age / tau1)
        fatigue += load * math.exp(-age / tau2)
    return fitness, fatigue


def _design(daily_tss, points, tau1, tau2):
    return [_impulse_features(daily_tss, day, tau1, tau2) for day, _ in points]


def _linear_fit(x, y):
    """Non-negative least squares with an unpenalized intercept and two gains."""
    if not x:
        return None, 0.0, 0.0, None, False
    a, b = zip(*[(fitness, -fatigue) for fitness, fatigue in x])
    ma, mb, my = (sum(v)/len(v) for v in (a,b,y))
    z = [(u-ma,v-mb,w-my) for u,v,w in zip(a,b,y)]
    aa, bb, ab, ay, by = (sum(v) for v in zip(*[(u*u,v*v,u*v,u*w,v*w) for u,v,w in z]))
    det = aa*bb-ab*ab
    gains = [(0.,0.)]
    if aa > 0: gains.append((max(0.,ay/aa),0.))
    if bb > 0: gains.append((0.,max(0.,by/bb)))
    if det > aa*bb*1e-8:
        g1,g2=(ay*bb-by*ab)/det,(by*aa-ay*ab)/det
        if g1 > 0 and g2 > 0: gains.append((g1,g2))
    def mse(pair):
        return sum((w-pair[0]*u-pair[1]*v)**2 for u,v,w in z)/len(y)
    k1,k2=min(gains,key=mse)
    return my-k1*ma-k2*mb,k1,k2,mse((k1,k2)),k1>0 and k2>0


def _candidate_grid() -> Iterable[tuple[float, float]]:
    for tau1 in (14.0, 21.0, 28.0, 35.0, 42.0, 56.0, 70.0, 84.0, 105.0, 120.0):
        for tau2 in (3.0, 5.0, 7.0, 10.0, 14.0, 21.0, 28.0, 35.0, 42.0):
            if tau1 > tau2:
                yield tau1, tau2


def _fit_at(daily_tss: Mapping[date, float], points: list[tuple[date, float]], tau1: float, tau2: float) -> dict[str, float | bool]:
    x = _design(daily_tss, points, tau1, tau2)
    intercept, k1, k2, mse, stable = _linear_fit(x, [value for _, value in points])
    return {"tau1_days": tau1, "tau2_days": tau2, "k1": k1, "k2": k2, "intercept": intercept, "mse": mse, "stable": stable and tau1 > tau2 > 0}


def _rmse(model: Mapping[str, float], daily_tss: Mapping[date, float], points: list[tuple[date, float]]) -> float:
    x = _design(daily_tss, points, float(model["tau1_days"]), float(model["tau2_days"]))
    return math.sqrt(sum((value - (float(model["intercept"]) + float(model["k1"]) * feature[0] - float(model["k2"]) * feature[1])) ** 2 for feature, (_, value) in zip(x, points)) / len(points))


def fit_banister(daily_tss: Mapping[date, float], performance: Iterable[tuple[date, float]]) -> dict:
    """Fit an individual Banister response with chronological validation.

    ``performance`` is one point per day.  A point on day D is predicted only from
    impulses dated before D; same-day load is never allowed to leak into it.
    The 42/7 model is the fallback and is always fit with the same linear response
    (intercept and independent non-negative gains) as the individual model.
    """
    if not isinstance(daily_tss, Mapping):
        raise TypeError("daily_tss must be a date-to-float mapping")
    loads: dict[date, float] = {}
    for day, value in daily_tss.items():
        if not isinstance(day, date):
            raise TypeError("daily_tss keys must be dates")
        number = float(value)
        if not math.isfinite(number) or number < 0:
            raise ValueError("daily_tss values must be finite and non-negative")
        loads[day] = number
    points = sorted(((day, float(value)) for day, value in performance), key=lambda item: item[0])
    if any(not isinstance(day, date) or not math.isfinite(value) for day, value in points):
        raise ValueError("performance must contain finite (date, value) points")
    if len({day for day, _ in points}) != len(points):
        raise ValueError("performance must contain at most one point per day")

    baseline = _fit_at(loads, points, BASELINE_TAU1, BASELINE_TAU2) if points else {
        "tau1_days": BASELINE_TAU1, "tau2_days": BASELINE_TAU2, "k1": 0.0, "k2": 0.0, "intercept": None, "mse": None, "stable": False}
    result = {
        "algorithm": ALGORITHM, "evidence_level": EVIDENCE_LEVEL,
        "n": len(points), "selected": "baseline_42_7", "accepted": False,
        "reason": None, "parameters": dict(baseline),
        "baseline": {**baseline, "rmse": math.sqrt(baseline["mse"]) if baseline["mse"] is not None else None},
        "metrics": {"cv": "chronological", "train_n": 0, "test_n": 0, "baseline_rmse": None, "individual_rmse": None, "improvement": None},
    }
    if len(points) < 15:
        result["reason"] = "insufficient_performance_points"
        return result

    train_n = max(12, int(len(points) * 0.7))  # at least three holdout points at the 15-point gate
    train, test = points[:train_n], points[train_n:]
    baseline_train = _fit_at(loads, train, BASELINE_TAU1, BASELINE_TAU2)
    best = min((_fit_at(loads, train, tau1, tau2) for tau1, tau2 in _candidate_grid()), key=lambda row: float(row["mse"]))
    baseline_rmse = _rmse(baseline_train, loads, test)
    individual_rmse = _rmse(best, loads, test)
    improvement = baseline_rmse - individual_rmse
    result["metrics"] = {"cv": "chronological", "train_n": len(train), "test_n": len(test), "baseline_rmse": baseline_rmse, "individual_rmse": individual_rmse, "improvement": improvement}
    if not bool(best["stable"]):
        result["reason"] = "unstable_individual_fit"
    elif not improvement > max(0.25, 0.02 * baseline_rmse):
        result["reason"] = "no_out_of_sample_improvement"
    else:
        full = _fit_at(loads, points, float(best["tau1_days"]), float(best["tau2_days"]))
        if not bool(full["stable"]):
            result["reason"] = "unstable_full_fit"
        else:
            result.update({"selected": "individual", "accepted": True, "parameters": full})
    return result


def power_curve_points(rows: Iterable[Mapping[str, object]], duration_s: int) -> list[tuple[date, float]]:
    """Adapt existing derived-session ``mmp_json`` rows to one power point per day.

    ``duration_s`` is intentionally a single fixed duration for a fit (300 or
    1200 seconds); the adapter does not combine 5- and 20-minute measures.
    """
    if duration_s not in (300, 1200):
        raise ValueError("duration_s must be 300 or 1200")
    out = []
    for row in rows:
        day = row.get("date_local")
        mmp = row.get("mmp_json")
        if not isinstance(day, date):
            day = date.fromisoformat(str(day)[:10])
        if isinstance(mmp, Mapping):
            value = mmp.get(str(duration_s), mmp.get(duration_s))
        else:
            import json
            value = json.loads(str(mmp)).get(str(duration_s)) if mmp is not None else None
        if value is not None and math.isfinite(float(value)) and float(value) > 0:
            out.append((day, float(value)))
    daily = {}
    for day, w in out:
        daily[day] = max(w, daily.get(day, 0))
    return sorted(daily.items())

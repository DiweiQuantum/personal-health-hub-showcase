"""Energy model v2: how much one stretch of time adds to or takes from the daily energy estimate. custom_unvalidated.

Structure only is borrowed from published work; every number here is our own choice, waiting for calibration:
  stress / recovery  US 7,330,752: exclude exercise and its recovery, then total resources as
                     c1 x (recovery time) x (recovery intensity) - c2 x (stress time) x (stress intensity)
  exercise           US 7,192,401: a cumulative fatigue quantity that rises with exercise intensity and falls back
                     during recovery (the excess-oxygen-consumption, "EPOC", idea)
  contexts           US 9,519,755: sleep, daytime and exercise are assessed separately
  background         Firstbeat white paper "Stress and Recovery Analysis Method Based on 24-hour HRV" (2014)
No patent text or vendor formula is reproduced. Our signals are heart rate and sparse SDNN, not the beat-to-beat data
those methods use.
"""
from __future__ import annotations

import math
from bisect import bisect_left
from contextlib import contextmanager
from typing import Iterable, NamedTuple

NAME = "stress-recovery-epoc-v2"

MODEL = {
    # daytime, per 15-minute quiet slot; delta = mean heart rate above the personal resting baseline (bpm)
    "c1_recovery_per_hour": 1.2,          # points per hour at recovery intensity 1
    "c2_stress_per_hour": 6.0,            # points per hour at stress intensity 1
    "stress_delta_zero": 12.0,            # at or below: no stress
    "stress_delta_full": 35.0,            # intensity 1
    "relax_delta_zero": 12.0,             # at or above: no recovery
    "relax_delta_full": 0.0,              # intensity 1
    "stress_hrv_weight": 0.25,            # intensity x (1 + weight x sd of ln SDNN below usual)
    "relax_hrv_weight": 0.25,             # intensity x (1 + weight x sd above usual)
    # sleep: the rate is scaled by sleep efficiency and by how low the heart rate is
    "sleep_per_hour": 2.0,
    "sleep_quality_floor": 0.50,          # efficiency below this (or unknown) counts as this
    "sleep_delta_free": 0.0,              # up to this much above resting: full intensity
    "sleep_delta_zero": 20.0,             # intensity falls linearly towards 0 here ...
    "sleep_intensity_floor": 0.50,        # ... but never below this
    # exercise: load rate per minute = a x h x exp(b x h), h = fraction of heart-rate reserve (Banister's public form)
    "epoc_load_a": 0.64,
    "epoc_load_b": 1.92,
    "epoc_cost_per_load": 0.23,           # points per unit of load while exercising
    "epoc_tail_per_load": 0.05,           # further points per unit of load, paid out during recovery ...
    "epoc_tau_min": 90.0,                 # ... as the fatigue falls back exponentially with this time constant
    "exercise_cap_per_hour": 20.0,
    "hr_hold_s": 300.0,                   # one heart-rate sample stands for at most this long
    "hr_coverage_min": 0.50,              # less of the workout covered: use the session's own load instead
}


@contextmanager
def overridden(**values):
    """Run with other coefficients (the calibration search); the configuration is restored afterwards."""
    unknown = set(values) - set(MODEL)
    if unknown:
        raise KeyError(sorted(unknown))
    before = dict(MODEL)
    MODEL.update(values)
    try:
        yield
    finally:
        MODEL.clear()
        MODEL.update(before)


def _unit(x: float) -> float:
    return max(0.0, min(1.0, x))


def stress_intensity(delta: float, hrv_z: float | None) -> float:
    base = _unit((delta - MODEL["stress_delta_zero"]) / (MODEL["stress_delta_full"] - MODEL["stress_delta_zero"]))
    return _unit(base * (1 + MODEL["stress_hrv_weight"] * max(0.0, -(hrv_z or 0.0))))


def recovery_intensity(delta: float, hrv_z: float | None) -> float:
    base = _unit((MODEL["relax_delta_zero"] - delta) / (MODEL["relax_delta_zero"] - MODEL["relax_delta_full"]))
    return _unit(base * (1 + MODEL["relax_hrv_weight"] * max(0.0, hrv_z or 0.0)))


def quiet_loads(delta: float, hrv_z: float | None, seconds: float) -> tuple[float, float]:
    """(drain, recovery) in points for a quiet stretch."""
    hours = seconds / 3600
    return (MODEL["c2_stress_per_hour"] * stress_intensity(delta, hrv_z) * hours,
            MODEL["c1_recovery_per_hour"] * recovery_intensity(delta, hrv_z) * hours)


def sleep_intensity(delta: float | None) -> float:
    if delta is None:                       # no heart rate or no baseline: judged by duration and efficiency alone
        return 1.0
    fall = max(0.0, delta - MODEL["sleep_delta_free"]) / (MODEL["sleep_delta_zero"] - MODEL["sleep_delta_free"])
    return max(MODEL["sleep_intensity_floor"], 1.0 - fall)


def sleep_charge(a: float, b: float, heart: list, resting: float | None, efficiency: float | None) -> float:
    """Points gained asleep from a to b: rate x quality x intensity x time, judged quarter hour by quarter hour.
    heart is sorted (epoch, bpm)."""
    quality = max(MODEL["sleep_quality_floor"], min(1.0, efficiency if efficiency is not None else 0.0))
    total, t = 0.0, a
    while t < b:
        end = min(b, t + 900)
        delta = None
        if resting is not None:
            values = [v for _, v in heart[bisect_left(heart, (t,)):bisect_left(heart, (end,))]]
            if values:
                delta = sum(values) / len(values) - resting
        total += MODEL["sleep_per_hour"] * quality * sleep_intensity(delta) * (end - t) / 3600
        t = end
    return total


class Fatigue(NamedTuple):
    start: float
    end: float
    pieces: tuple                 # (from, to, load) while exercising, in order
    total: float                  # accumulated load at the end
    basis: str                    # "heart_rate" or "session_load"


def load_rate(reserve: float) -> float:
    """Load per minute at this fraction of heart-rate reserve; rises faster than linearly."""
    h = _unit(reserve)
    return MODEL["epoc_load_a"] * h * math.exp(MODEL["epoc_load_b"] * h)


def fatigue(start: float, end: float, heart: Iterable[tuple], hr_rest: float | None, hr_max: float | None,
            session_load: float | None) -> Fatigue | None:
    """The cumulative load of one workout from its heart rate, or from the session's load spread evenly when the heart
    rate or the personal limits are missing; None when there is neither."""
    pieces, covered = [], 0.0
    samples = sorted((t, v) for t, v in heart if start <= t < end and 25 <= v <= 230)
    if samples and hr_rest and hr_max and hr_max > hr_rest:
        for i, (t, bpm) in enumerate(samples):
            until = min(end, samples[i + 1][0] if i + 1 < len(samples) else end, t + MODEL["hr_hold_s"])
            if until > t:
                pieces.append((t, until, load_rate((bpm - hr_rest) / (hr_max - hr_rest)) * (until - t) / 60))
                covered += until - t
    if end > start and covered / (end - start) >= MODEL["hr_coverage_min"]:
        scale = (end - start) / covered                 # the uncovered minutes are taken to be like the covered ones
        pieces = [(a, b, load * scale) for a, b, load in pieces]
        return Fatigue(start, end, tuple(pieces), sum(p[2] for p in pieces), "heart_rate")
    if session_load is None or end <= start:
        return None
    return Fatigue(start, end, ((start, end, session_load),), session_load, "session_load")


def fatigue_at(item: Fatigue, t: float) -> float:
    """Accumulated while exercising (never falls), then falling back exponentially."""
    if t <= item.end:
        return sum(load * _unit((t - a) / (b - a)) for a, b, load in item.pieces)
    return item.total * math.exp(-(t - item.end) / (MODEL["epoc_tau_min"] * 60))


def exercise_cost(item: Fatigue, a: float, b: float) -> float:
    """Points this workout costs between a and b: in proportion to the load accumulated there, plus the recovery tail in
    proportion to how far the fatigue fell back there."""
    during = 0.0
    if a < item.end and b > item.start:
        during = MODEL["epoc_cost_per_load"] * (fatigue_at(item, min(b, item.end)) - fatigue_at(item, max(a, item.start)))
    tail = 0.0
    if b > item.end:
        tail = MODEL["epoc_tail_per_load"] * (fatigue_at(item, max(a, item.end)) - fatigue_at(item, b))
    return during + tail

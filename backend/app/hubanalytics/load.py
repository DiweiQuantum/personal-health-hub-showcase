"""Versioned, sport-aware training-load candidate calculations.

This module is pure Python: callers provide samples and confirmed settings.  It deliberately
returns a typed-ish dictionary schema so cycling, running, swimming, and future sports can
share the same adapter without summing incompatible units.  The candidate is staging-only;
legacy Banister TRIMP remains the production/default load in :mod:`jobs`.
"""
from __future__ import annotations

import math
import statistics
from bisect import bisect_right
from collections import defaultdict
from datetime import date, timedelta
from typing import Any, Iterable, Mapping, Sequence

ALGORITHM_VERSION = "load-candidate-v3"
NP_ALGORITHM = "cycling-np-gap-aware-30s-v1"
TRIMP_ALGORITHM = "banister-per-sample-dt-v1"
CTL_TAU_DAYS, ATL_TAU_DAYS = 42.0, 7.0
MIN_FIT_SAMPLES, MIN_FIT_R2 = 30, 0.35


def trimp_coefficient(sex: str | None = None, config_override: float | None = None) -> float:
    """Return Banister's coefficient; explicit config wins over athlete_profile sex."""
    if config_override is not None:
        value = float(config_override)
        if not math.isfinite(value) or value <= 0:
            raise ValueError("trimp coefficient override must be positive")
        return value
    return 1.67 if str(sex or "").strip().lower() == "female" else 1.92


def parameters(*, ftp_w: float | None = None, sex: str | None = None,
                trimp_k_override: float | None = None, hr_rest: float | None = None,
                hr_max: float | None = None) -> dict[str, Any]:
    """Central parameter contract.  ``ftp_w`` must already be confirmed as-of the activity."""
    if ftp_w is not None and (not math.isfinite(ftp_w) or ftp_w <= 0):
        raise ValueError("ftp_w must be positive")
    if any(v is not None and (not math.isfinite(v) or v <= 0) for v in (hr_rest, hr_max)):
        raise ValueError("heart-rate parameters must be finite and positive")
    if hr_rest is not None and hr_max is not None and hr_max <= hr_rest:
        raise ValueError("hr_max must exceed hr_rest")
    return {"ftp_w": ftp_w, "sex": sex or "male_default", "trimp_k": trimp_coefficient(sex, trimp_k_override),
            "hr_rest": hr_rest, "hr_max": hr_max, "ctl_tau_days": CTL_TAU_DAYS,
            "atl_tau_days": ATL_TAU_DAYS, "np_window_s": 30, "algorithm_version": ALGORITHM_VERSION}


def _timestamp(sample: Mapping[str, Any]) -> float:
    value = sample.get("timestamp", sample.get("t"))
    if isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value):
        return float(value)
    raise ValueError("sample timestamp/t is required")


def _value(sample: Mapping[str, Any], *names: str) -> float | None:
    for name in names:
        value = sample.get(name)
        if isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(float(value)):
            return float(value)
    return None


def _segments(samples: Sequence[Mapping[str, Any]], max_gap_s: float = 10.0) -> list[list[Mapping[str, Any]]]:
    ordered = sorted(samples, key=_timestamp)
    out: list[list[Mapping[str, Any]]] = []
    for sample in ordered:
        if not out or _timestamp(sample) - _timestamp(out[-1][-1]) > max_gap_s:
            out.append([])
        out[-1].append(sample)
    return out


def _duration_weights(segment: Sequence[Mapping[str, Any]], *, max_gap_s: float = 10.0) -> list[float]:
    """Per-sample Δt, excluding gaps but retaining the final sample's observed 1 s."""
    if not segment:
        return []
    weights = []
    for i, sample in enumerate(segment):
        dt = _timestamp(segment[i + 1]) - _timestamp(sample) if i + 1 < len(segment) else 1.0
        weights.append(max(0.0, min(dt, max_gap_s)))
    return weights


def gap_aware_normalized_power(samples: Sequence[Mapping[str, Any]], window_s: int = 30,
                               max_gap_s: float = 10.0) -> float | None:
    """Time-weighted 30-second rolling fourth-power NP, never crossing a data gap."""
    if not math.isfinite(window_s) or window_s <= 0 or not math.isfinite(max_gap_s) or max_gap_s <= 0:
        raise ValueError("window_s and max_gap_s must be finite and positive")
    valid = []
    for sample in samples:
        power = _value(sample, "power_w", "power", "watts")
        if power is not None and power >= 0:
            valid.append({"timestamp": _timestamp(sample), "power_w": power})
    def fourth_powers():
        for segment in _segments(valid, max_gap_s):
            origin = _timestamp(segment[0])
            times = [_timestamp(s) - origin for s in segment]
            powers = [s["power_w"] for s in segment]
            weights = _duration_weights(segment, max_gap_s=max_gap_s)
            times.append(times[-1] + weights[-1])
            prefix = [0.0]
            for power, dt in zip(powers, weights):
                prefix.append(prefix[-1] + power * dt)

            def integral(t: float) -> float:
                i = bisect_right(times, t) - 1
                return prefix[i] + powers[i] * (t - times[i]) if i < len(powers) else prefix[i]

            # Sample the rolling mean on a uniform 1 s clock, including exact-width runs.
            # Standard NP raises the *mean* to the fourth power, not each raw sample.
            for i in range(math.floor(times[-1] - window_s + 1e-9) + 1):
                yield ((integral(min(i + window_s, times[-1])) - integral(i)) / window_s) ** 4

    try:
        return statistics.fmean(fourth_powers()) ** 0.25
    except statistics.StatisticsError:
        return None


def _sample_trimp(samples: Sequence[Mapping[str, Any]], hr_rest: float | None,
                  hr_max: float | None, k: float) -> tuple[float | None, float, int]:
    if hr_rest is None or hr_max is None or hr_max <= hr_rest:
        return None, 0.0, 0
    total, activity_s, used = 0.0, 0.0, 0
    valid = [s for s in samples if (hr := _value(s, "hr_bpm", "heart_rate", "hr")) is not None and hr > 0]
    for segment in _segments(valid):
        weights = _duration_weights(segment)
        for sample, dt in zip(segment, weights):
            hr = _value(sample, "hr_bpm", "heart_rate", "hr")
            if hr is None or hr <= 0 or dt <= 0:
                continue
            ratio = min(1.0, max(0.0, (hr - hr_rest) / (hr_max - hr_rest)))
            total += (dt / 60.0) * ratio * 0.64 * math.exp(k * ratio)
            activity_s += dt
            used += 1
    return (total if used else None), activity_s, used


def session_load(samples: Sequence[Mapping[str, Any]], *, sport: str, ftp_w: float | None = None,
                 hr_rest: float | None = None, hr_max: float | None = None,
                 sex: str | None = None, trimp_k_override: float | None = None,
                 elapsed_duration_s: float | None = None) -> dict[str, Any]:
    """Return one reusable session-load record; all fields are explicitly unit-labelled."""
    is_cycling = sport in {"ride", "cycling"}
    ftp_w = ftp_w if is_cycling else None
    p = parameters(ftp_w=ftp_w, sex=sex, trimp_k_override=trimp_k_override, hr_rest=hr_rest, hr_max=hr_max)
    ordered = sorted(samples, key=_timestamp)
    def has_signal(sample):
        power = _value(sample, "power_w", "power", "watts")
        hr = _value(sample, "hr_bpm", "heart_rate", "hr")
        return (is_cycling and power is not None and power >= 0) or (hr is not None and hr > 0)

    active_s = sum(sum(_duration_weights(seg)) for seg in _segments([s for s in ordered if has_signal(s)]))
    elapsed_s = float(elapsed_duration_s) if elapsed_duration_s is not None else (
        _timestamp(ordered[-1]) - _timestamp(ordered[0]) + 1.0 if ordered else 0.0)
    power_samples = [s for s in ordered if is_cycling and (pwr := _value(s, "power_w", "power", "watts")) is not None and pwr >= 0]
    power_s = sum(sum(_duration_weights(seg)) for seg in _segments(power_samples))
    np_w = gap_aware_normalized_power(power_samples)
    trimp, trimp_active_s, trimp_n = _sample_trimp(ordered, hr_rest, hr_max, p["trimp_k"])
    tss = None
    if np_w is not None and ftp_w:
        intensity = np_w / ftp_w
        tss = power_s * intensity ** 2 / 36.0
    fallback = "none"
    if is_cycling and tss is None and trimp is not None:
        fallback = "partial_hr_trimp"
    elif not active_s:
        fallback = "no_samples"
    elif (is_cycling and tss is None) or (not is_cycling and trimp is None):
        fallback = "legacy_summary_only"
    flags = []
    if elapsed_s > active_s * 1.2 and active_s > 0:
        flags.append("elapsed_exceeds_activity")
    return {"schema_version": "load-session-v2", "algorithm_version": ALGORITHM_VERSION,
            "sport": sport, "units": {"np_w": "W", "ftp_w": "W", "tss": "points",
            "trimp": "points", "elapsed_duration_s": "s", "active_duration_s": "s"},
            "elapsed_duration_s": elapsed_s, "active_duration_s": active_s, "np_w": np_w,
            "tss_duration_s": power_s, "tss_duration_basis": "power_samples",
            "ftp_w": ftp_w, "intensity_factor": (np_w / ftp_w if np_w is not None and ftp_w else None),
            "tss": tss, "trimp": trimp, "trimp_samples": trimp_n, "trimp_duration_s": trimp_active_s,
            "fallback": fallback, "flags": flags, "parameters": p}


def cycling_load(samples: Sequence[Mapping[str, Any]], *, ftp_w: float | None, **kwargs: Any) -> dict[str, Any]:
    """Build a cycling session candidate; use :func:`session_load` for other sports."""
    return session_load(samples, sport="cycling", ftp_w=ftp_w, **kwargs)


def fit_power_hr_to_tss(records: Iterable[Mapping[str, Any]], *, min_samples: int = MIN_FIT_SAMPLES,
                        min_r2: float = MIN_FIT_R2) -> dict[str, Any]:
    """Fit TSS from paired power/HR records; reject small, weak, or unstable fits."""
    rows = []
    for record in records:
        p, h, t = (_value(record, k) for k in ("power_w", "hr_bpm", "tss"))
        if p is not None and h is not None and t is not None:
            rows.append((p, h, t))
    out = {"fit_type": "ols_power_hr", "r2": None, "n": len(rows), "stable": False, "accepted": False,
           "coefficients": None, "reason": None}
    if len(rows) < max(3, min_samples):
        out["reason"] = "sample_gate"
        return out
    p_mean, h_mean, mean = map(statistics.fmean, zip(*rows))
    centered = [(p - p_mean, h - h_mean, t - mean) for p, h, t in rows]
    pp = sum(p*p for p, _, _ in centered)
    hh = sum(h*h for _, h, _ in centered)
    ph = sum(p*h for p, h, _ in centered)
    det = pp*hh - ph*ph
    if not math.isfinite(det) or det <= 1e-8 * pp * hh:
        out["reason"] = "unstable_matrix"
        return out
    pt = sum(p*t for p, _, t in centered)
    ht = sum(h*t for _, h, t in centered)
    bp, bh = (pt*hh - ht*ph)/det, (ht*pp - pt*ph)/det
    beta = (mean - bp*p_mean - bh*h_mean, bp, bh)
    sst = sum(t*t for _, _, t in centered)
    sse = sum((t - bp*p - bh*h)**2 for p, h, t in centered)
    r2 = 1.0 - sse / sst if sst else 0.0
    stable = all(math.isfinite(v) for v in (*beta, r2)) and max(abs(v) for v in beta) < 1e6
    out.update(r2=r2 if math.isfinite(r2) else None, stable=stable,
               coefficients=dict(zip(("intercept", "power_w", "hr_bpm"), beta)) if stable else None,
               accepted=stable and r2 >= min_r2)
    out["reason"] = None if out["accepted"] else "stability_or_r2_gate"
    return out


def chronological_banister(records: Iterable[Mapping[str, Any]], *, tau_days: float = 42.0) -> list[dict[str, Any]]:
    """Apply a chronological EWMA adapter; input order is never trusted."""
    if not math.isfinite(tau_days) or tau_days <= 0:
        raise ValueError("tau_days must be finite and positive")
    daily = defaultdict(float)
    for row in records:
        day = date.fromisoformat(str(row["date"])[:10])
        daily[day] += float(row.get("load", row.get("trimp", 0.0)) or 0.0)
    state = 0.0; out = []; previous = None
    alpha = -math.expm1(-1 / tau_days)
    for day, load in sorted(daily.items()):
        gap = (day - previous).days if previous else 1
        state = state * math.exp(-gap / tau_days) + load * alpha
        out.append({"date": day.isoformat(), "load": load, "banister_state": state, "gap_days": gap})
        previous = day
    return out


def replay_365d(records: Iterable[Mapping[str, Any]], end: date) -> dict[str, Any]:
    """Offline deterministic 365-day replay with 42/7 CTL/ATL; no database or production access."""
    first = end - timedelta(days=364)
    by_day = defaultdict(float)
    for row in records:
        day = date.fromisoformat(str(row["date"])[:10])
        if first <= day <= end:
            by_day[day] += float(row.get("load", row.get("tss", 0.0)) or 0.0)
    ctl = atl = 0.0; rows = []
    for i in range(365):
        day = first + timedelta(days=i); load = by_day[day]
        tsb = ctl - atl
        ctl += (load - ctl) * (1 - math.exp(-1 / CTL_TAU_DAYS))
        atl += (load - atl) * (1 - math.exp(-1 / ATL_TAU_DAYS))
        rows.append({"date": day.isoformat(), "load": load, "ctl": ctl, "atl": atl, "tsb": tsb})
    return {"schema_version": "load-replay-v2", "algorithm_version": ALGORITHM_VERSION,
            "window_days": 365, "rows": rows, "final": rows[-1]}


def fit_trimp_to_tss(pairs: Iterable[tuple[float | None, float | None]]) -> dict[str, Any]:
    """Positive linear calibration through zero, so zero effort maps to zero TSS."""
    valid = [(x, y) for x, y in pairs if x is not None and y is not None and x > 0 and y > 0]
    result = {"fit_type": "linear_through_zero", "n": len(valid), "slope": None, "r2": None,
              "accepted": False, "min_samples": MIN_FIT_SAMPLES, "min_r2": MIN_FIT_R2}
    if not valid:
        return result
    slope = sum(x*y for x, y in valid) / sum(x*x for x, _ in valid)
    mean = statistics.fmean(y for _, y in valid)
    sst = sum((y - mean)**2 for _, y in valid)
    r2 = 1 - sum((y - slope*x)**2 for x, y in valid) / sst if sst else None
    result.update(slope=slope, r2=r2,
                  accepted=len(valid) >= MIN_FIT_SAMPLES and 0 < slope < 10 and r2 is not None and r2 >= MIN_FIT_R2)
    return result

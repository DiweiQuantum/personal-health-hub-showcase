"""Pure analytics functions (no I/O). Formulas follow published definitions.

Training load
  Banister TRIMP (Banister 1991; Morton, Fitz-Clarke & Banister 1990):
    TRIMP = minutes * HRr * 0.64 * exp(k * HRr),  HRr = (HRavg - HRrest) / (HRmax - HRrest)
    k = 1.92 (the coefficient published for men; 1.67 for women). HRr is clamped to [0, 1].
  CTL / ATL: exponentially weighted daily load with time constants 42 and 7 days
    x_t = x_{t-1} + (load_t - x_{t-1}) * (1 - exp(-1 / tau))
  TSB (form) for day t = CTL_{t-1} - ATL_{t-1}  (state at the start of the day).

Personal baseline (Plews et al. 2012/2013; Buchheit 2014 style, robust variant)
  ln-transform the daily value; baseline = median and MAD of the 28 values-window that
  ends 7 days before the day; position of the 7-day rolling mean of ln values versus the
  baseline, with a band of 0.5 * 1.4826 * MAD. Reported as above / within / below only;
  no health interpretation.
"""
from __future__ import annotations

import math
import statistics
from datetime import date, timedelta
from typing import Iterable, Sequence

LOAD_ALGORITHM = "banister-trimp-ewma-v1"
BASELINE_ALGORITHM = "ln-median-mad-7v28-v1"


def banister_trimp(duration_s: float | None, avg_hr: float | None, hr_rest: float | None,
                   hr_max: float | None, k: float = 1.92) -> float | None:
    if None in (duration_s, avg_hr, hr_rest, hr_max) or duration_s <= 0 or hr_max <= hr_rest:
        return None
    hrr = min(1.0, max(0.0, (avg_hr - hr_rest) / (hr_max - hr_rest)))
    return (duration_s / 60.0) * hrr * 0.64 * math.exp(k * hrr)


def percentile(values: Sequence[float], q: float) -> float:
    ordered = sorted(values)
    if not ordered:
        raise ValueError("empty")
    position = (len(ordered) - 1) * q
    low, high = math.floor(position), math.ceil(position)
    return ordered[low] + (ordered[high] - ordered[low]) * (position - low)


def ewma_load(daily_load: dict[date, float], start: date, end: date,
              ctl_tau: float = 42.0, atl_tau: float = 7.0) -> list[dict]:
    """Daily CTL/ATL/TSB from start to end inclusive; days without load count as 0."""
    a_ctl, a_atl = 1 - math.exp(-1 / ctl_tau), 1 - math.exp(-1 / atl_tau)
    ctl = atl = 0.0
    rows = []
    day = start
    while day <= end:
        tsb = ctl - atl
        load = daily_load.get(day, 0.0)
        ctl += (load - ctl) * a_ctl
        atl += (load - atl) * a_atl
        rows.append({"date": day, "load": load, "ctl": ctl, "atl": atl, "tsb": tsb})
        day += timedelta(days=1)
    return rows


def robust_baseline(series: dict[date, float], *, window: int = 28, recent: int = 7,
                    min_baseline: int = 14, min_recent: int = 4) -> list[dict]:
    """Position of the 7-day ln mean versus a robust baseline of the preceding window."""
    logs = {d: math.log(v) for d, v in series.items() if v is not None and v > 0}
    rows = []
    for day in sorted(logs):
        recent_vals = [logs[d] for d in (day - timedelta(days=i) for i in range(recent)) if d in logs]
        base_days = (day - timedelta(days=recent + i) for i in range(window))
        base_vals = [logs[d] for d in base_days if d in logs]
        row = {"date": day, "value": series[day], "ln_value": logs[day], "baseline_n": len(base_vals),
               "recent_n": len(recent_vals), "rolling7_mean_ln": None, "baseline_median_ln": None,
               "baseline_mad_ln": None, "z7": None, "state": "insufficient_data"}
        if len(recent_vals) >= min_recent:
            row["rolling7_mean_ln"] = statistics.fmean(recent_vals)
        if len(base_vals) >= min_baseline and row["rolling7_mean_ln"] is not None:
            median = statistics.median(base_vals)
            mad = statistics.median(abs(v - median) for v in base_vals)
            scale = 1.4826 * mad
            row.update(baseline_median_ln=median, baseline_mad_ln=mad)
            diff = row["rolling7_mean_ln"] - median
            if scale > 0:
                row["z7"] = diff / scale
                band = 0.5 * scale
                row["state"] = "above" if diff > band else "below" if diff < -band else "within"
            else:
                row["state"] = "within" if diff == 0 else ("above" if diff > 0 else "below")
        rows.append(row)
    return rows


def pearson(xs: Iterable[float], ys: Iterable[float]) -> float | None:
    xs, ys = list(xs), list(ys)
    if len(xs) < 3 or len(xs) != len(ys):
        return None
    mx, my = statistics.fmean(xs), statistics.fmean(ys)
    sx = math.sqrt(sum((x - mx) ** 2 for x in xs)); sy = math.sqrt(sum((y - my) ** 2 for y in ys))
    if sx == 0 or sy == 0:
        return None
    return sum((x - mx) * (y - my) for x, y in zip(xs, ys)) / (sx * sy)

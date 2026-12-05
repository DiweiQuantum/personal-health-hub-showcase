"""L2 pure feature functions (no I/O). Each formula names its published source.

Streams are resampled to a 1-second grid keyed by absolute epoch second. A gap of up to
MAX_FILL_S seconds is forward-filled; a longer gap breaks the series (moving-time convention),
so pauses never count as effort or rest. Callers drop missing or implausible samples first, so
a short sensor dropout is bridged like any other short gap.

Session features
  HR zones (Edwards 1993): fraction of HRmax, z1 50-60 %, z2 60-70, z3 70-80, z4 80-90,
    z5 >= 90; below 50 % is z0. Edwards TRIMP = sum(minutes in zone k * k), k = 1..5.
  Normalized power (Coggan; Allen & Coggan, Training and Racing with a Power Meter):
    30-s rolling mean, raised to the 4th power, averaged, 4th root. Only when >= 20 min of power.
  Mean-maximal power: best rolling mean over 5 s, 1, 5 and 20 min within contiguous segments.
  Efficiency factor (Friel): NP / mean HR (cycling); mean speed in m/min / mean HR (running).
  Aerobic decoupling (Friel, Pw:HR): first 10 min excluded; output/HR of the first half versus
    the second half of the paired seconds, (r1 - r2) / r1 * 100. Needs >= 60 min paired.
  IF / TSS (Coggan) only when an FTP is on record: IF = NP / FTP, TSS = s * NP * IF / (FTP * 3600) * 100.

Glucose (Battelino et al. 2019, International Consensus on Time in Range, Diabetes Care 42:1593;
  Bergenstal et al. 2018, GMI, Diabetes Care 41:2275)
  mean, SD, CV = SD / mean * 100; % readings 70-180, 70-140 (TITR), < 70, < 54, > 180, > 250;
  GMI (%) = 3.31 + 0.02392 * mean mg/dL, reported only with >= 14 days and >= 70 % coverage.

Weekly load monotony and strain (Foster 1998, Med Sci Sports Exerc 30:1164):
  monotony = mean daily load / SD of daily load over the 7 days; strain = weekly load * monotony.
"""
from __future__ import annotations

import math
import os
import statistics
from typing import Iterable, Sequence

SESSION_ALGORITHM = "session-features-v1"  # dropout bridging decided before first deploy
DAILY_ALGORITHM = "daily-health-v4"  # v2: Apple-first sources; v3 (2026-11-22): CGM first-24h sensor flag;
# v4 (2026-11-23): HealthKit only (no intervals.icu wellness), sleep metrics computed from raw samples
PERIOD_ALGORITHM = "period-summary-v1"

MAX_FILL_S = 10
MMP_WINDOWS = (5, 60, 300, 1200)
ZONE_EDGES = (0.5, 0.6, 0.7, 0.8, 0.9)


def to_grid(times: Sequence[float], values: Sequence[float | None], max_fill: int = MAX_FILL_S) -> dict[int, float]:
    """{epoch_second: value}; forward-fill gaps <= max_fill s, break on longer gaps or None."""
    out: dict[int, float] = {}
    n = min(len(times), len(values))
    for i in range(n):
        v = values[i]
        if v is None:
            continue
        t0 = int(math.floor(times[i]))
        if i + 1 < n:
            dt = int(math.floor(times[i + 1])) - t0
            span = dt if 0 < dt <= max_fill else 1
        else:
            span = 1
        for s in range(span):
            out.setdefault(t0 + s, v)
    return out


def segments(grid: dict[int, float]) -> list[list[float]]:
    """Contiguous runs of seconds."""
    runs: list[list[float]] = []
    previous = None
    for second in sorted(grid):
        if previous is None or second != previous + 1:
            runs.append([])
        runs[-1].append(grid[second])
        previous = second
    return runs


def hr_zones(hr: dict[int, float], hr_max: float | None) -> dict | None:
    if not hr or not hr_max:
        return None
    seconds = [0] * 6
    for value in hr.values():
        fraction = value / hr_max
        zone = sum(fraction >= edge for edge in ZONE_EDGES)
        seconds[zone] += 1
    edwards = sum(seconds[k] / 60.0 * k for k in range(1, 6))
    return {"zone_s": seconds, "edwards_trimp": edwards}


def rolling_means(values: Sequence[float], window: int) -> list[float]:
    if len(values) < window:
        return []
    out, total = [], sum(values[:window])
    out.append(total / window)
    for i in range(window, len(values)):
        total += values[i] - values[i - window]
        out.append(total / window)
    return out


def normalized_power(power: dict[int, float], min_seconds: int = 1200) -> float | None:
    if len(power) < min_seconds:
        return None
    fourth = [m ** 4 for run in segments(power) for m in rolling_means(run, 30)]
    if not fourth:
        return None
    return statistics.fmean(fourth) ** 0.25


def mean_max(power: dict[int, float], windows: Iterable[int] = MMP_WINDOWS) -> dict[str, float | None]:
    runs = segments(power)
    out: dict[str, float | None] = {}
    for w in windows:
        best = None
        for run in runs:
            means = rolling_means(run, w)
            if means:
                m = max(means)
                best = m if best is None or m > best else best
        out[str(w)] = best
    return out


def decoupling(output: dict[int, float], hr: dict[int, float], *, skip_s: int = 600,
               min_paired_s: int = 3600) -> float | None:
    if not output or not hr:
        return None
    start = min(min(output), min(hr)) + skip_s
    paired = [(output[s], hr[s]) for s in sorted(output) if s >= start and s in hr]
    if len(paired) < min_paired_s:
        return None
    half = len(paired) // 2
    first, second = paired[:half], paired[half:]
    r1 = statistics.fmean(o for o, _ in first) / statistics.fmean(h for _, h in first)
    r2 = statistics.fmean(o for o, _ in second) / statistics.fmean(h for _, h in second)
    if r1 <= 0:
        return None
    return (r1 - r2) / r1 * 100.0


def tss(seconds: float, np_w: float | None, ftp: float | None) -> tuple[float | None, float | None]:
    if not np_w or not ftp or ftp <= 0:
        return None, None
    intensity = np_w / ftp
    return intensity, seconds * np_w * intensity / (ftp * 3600.0) * 100.0


def glucose_summary(readings: Sequence[float], expected: float | None = None) -> dict | None:
    """Distribution metrics for mg/dL readings. expected = readings a full-coverage period would hold."""
    values = [v for v in readings if v is not None and 10 <= v <= 600]
    if not values:
        return None
    n = len(values)
    mean = statistics.fmean(values)
    sd = statistics.pstdev(values) if n > 1 else 0.0

    def pct(predicate) -> float:
        return 100.0 * sum(1 for v in values if predicate(v)) / n

    return {
        "n": n, "mean": mean, "sd": sd, "cv": sd / mean * 100.0,
        "coverage": None if not expected else min(1.0, n / expected),
        "tir_70_180": pct(lambda v: 70 <= v <= 180), "titr_70_140": pct(lambda v: 70 <= v <= 140),
        "tbr_70": pct(lambda v: v < 70), "tbr_54": pct(lambda v: v < 54),
        "tar_180": pct(lambda v: v > 180), "tar_250": pct(lambda v: v > 250),
    }


def gmi(mean_mg_dl: float | None, days_with_data: int, coverage: float | None) -> float | None:
    if mean_mg_dl is None or days_with_data < 14 or coverage is None or coverage < 0.7:
        return None
    return 3.31 + 0.02392 * mean_mg_dl


def nominal_interval_s(times: Sequence[float]) -> float | None:
    """Median spacing of CGM readings, clamped to 60-900 s (1-15 min sensors)."""
    ordered = sorted(times)
    gaps = [b - a for a, b in zip(ordered, ordered[1:]) if b > a]
    if len(gaps) < 3:
        return None
    return min(900.0, max(60.0, statistics.median(gaps)))


def merge_intervals(intervals: Iterable[tuple[float, float]]) -> float:
    """Total seconds covered by possibly overlapping [start, end) intervals."""
    total, current = 0.0, None
    for start, end in sorted(i for i in intervals if i[1] > i[0]):
        if current is None or start > current[1]:
            if current:
                total += current[1] - current[0]
            current = [start, end]
        else:
            current[1] = max(current[1], end)
    if current:
        total += current[1] - current[0]
    return total


def monotony_strain(daily_loads: Sequence[float]) -> tuple[float | None, float | None]:
    if len(daily_loads) != 7:
        return None, None
    sd = statistics.stdev(daily_loads)  # sample SD, as in Foster's spreadsheet method
    if sd == 0:
        return None, None
    mono = statistics.fmean(daily_loads) / sd
    return mono, sum(daily_loads) * mono


# --- CGM source merge (2026-11-22) ------------------------------------------------------
CGM_DUPLICATE_S = 150      # two readings this close are the same sensor reading
CGM_AGREE_MG_DL = 3.0      # median |difference| at overlapping times for two sources to count as one sensor


def _median_gap(times: list[float]) -> float:
    gaps = [b - a for a, b in zip(times, times[1:]) if b > a]
    return statistics.median(gaps) if len(gaps) >= 2 else float("inf")


def cgm_priority() -> tuple[str, ...]:
    """Source families in the order they should lead, e.g. "healthkit,nightscout". Empty: the most complete leads."""
    return tuple(p.strip() for p in os.environ.get("PERSONAL_HEALTH_HUB_CGM_PRIORITY", "").split(",") if p.strip())


def merge_cgm_sources(sources: dict[str, list[tuple]], marks: dict | None = None,
                      stats: dict | None = None) -> tuple[list[tuple], list[str]]:
    """Union of sources that carry the same CGM sensor (items are (t, value, ...)).

    A reading of another source within CGM_DUPLICATE_S of one already taken and differing by at most
    CGM_AGREE_MG_DL is the same reading: it is kept once and both sources are noted in marks[time]. Within the same
    time window but differing by more, the reading already taken stands (counted as a conflict). `stats` receives
    duplicates, conflicts and the readings each further source added.
    The base is the source with the most readings (or the first family named by cgm_priority()). Another CGM-like source (median spacing <= 15 min)
    adds its readings only at times with no base reading within CGM_DUPLICATE_S, and only if, where
    both have a reading, they agree (median |diff| <= CGM_AGREE_MG_DL); a source that disagrees is a
    different sensor and is not mixed in. Values are never averaged. Returns (merged items, labels used).
    """
    series = {k: sorted(v) for k, v in sources.items() if v}
    if not series:
        return [], []
    first = cgm_priority()
    rank = lambda k: next((i for i, p in enumerate(first) if k.startswith(p)), len(first))
    order = sorted(series, key=lambda k: (rank(k), -len(series[k]), k))
    base = order[0]
    merged = list(series[base])
    times = sorted(item[0] for item in merged)
    values = {item[0]: item[1] for item in merged}
    used = [base]
    counted = {"duplicates": 0, "conflicts": 0, "added": 0}
    if marks is not None:
        marks.update({item[0]: [base] for item in merged})
    if stats is not None:
        stats.update(counted)
    if _median_gap(times) > 900:
        return merged, used
    import bisect
    for label in order[1:]:
        cand = series[label]
        if _median_gap([item[0] for item in cand]) > 900:
            continue
        diffs = []
        for item in cand:
            i = bisect.bisect_left(times, item[0] - CGM_DUPLICATE_S)
            if i < len(times) and times[i] <= item[0] + CGM_DUPLICATE_S:
                diffs.append(abs(item[1] - values[times[i]]))
        if diffs and statistics.median(diffs) > CGM_AGREE_MG_DL:
            continue                                      # a different sensor: keep it out
        added = 0
        for item in cand:
            i = bisect.bisect_left(times, item[0] - CGM_DUPLICATE_S)
            if i < len(times) and times[i] <= item[0] + CGM_DUPLICATE_S:
                near = [t for t in times[i:i + 4] if t <= item[0] + CGM_DUPLICATE_S]
                closest = min(near, key=lambda t: abs(t - item[0]))
                if abs(values[closest] - item[1]) <= CGM_AGREE_MG_DL:
                    counted["duplicates"] += 1
                    if marks is not None and label not in marks[closest]:
                        marks[closest].append(label)
                else:
                    counted["conflicts"] += 1
                continue
            if marks is not None:
                marks[item[0]] = [label]
            counted["added"] += 1
            bisect.insort(times, item[0])
            values[item[0]] = item[1]
            merged.append(item)
            added += 1
        if added or diffs:
            used.append(label)
    if stats is not None:
        stats.update(counted)
    return sorted(merged), used

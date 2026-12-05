"""Read-only candidate cycling durability from observed cumulative energy and power."""
from __future__ import annotations

import json
import math
import sqlite3
from bisect import bisect_right
from datetime import date, timedelta
from typing import Any, Iterable, Mapping, Sequence

from ..checkin import today_hkt

ALGORITHM = "cycling-durability-v1"
EVIDENCE_LEVEL = "custom_unvalidated"
ENERGY_THRESHOLDS_KJ = (0.0, 1000.0, 2000.0, 3000.0)
WINDOWS_S = (300, 1200)
MAX_GAP_S = 10.0


def _num(value: Any) -> float | None:
    return float(value) if isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value) else None


def _t(row: Mapping[str, Any]) -> float | None:
    return _num(row.get("timestamp", row.get("t")))


def _p(row: Mapping[str, Any]) -> float | None:
    value = _num(row.get("power_w", row.get("power", row.get("watts"))))
    return value if value is not None and value >= 0 else None


def _energy(row: Mapping[str, Any]) -> float | None:
    value = _num(row.get("energy_kj", row.get("cumulative_energy_kj", row.get("energy"))))
    return value if value is not None and value >= 0 else None


def _continuous_best(rows, window_s: int, max_gap_s: float) -> dict[str, Any] | None:
    runs = []
    current = []
    for t, power in rows:
        if current and (power is None or t - current[-1][0] > max_gap_s):
            runs.append(current)
            current = []
        if power is not None:
            if current and current[-1][0] == t:
                current[-1] = (t, power)
            else:
                current.append((t, power))
    if current:
        runs.append(current)
    best = None
    for run in runs:
        origin = run[0][0]
        times = [t - origin for t, _ in run]
        times.append(times[-1] + min(1, max_gap_s))
        limit = times[-1] - window_s
        if limit < 0:
            continue
        prefix = [0.0]
        for i, (_, power) in enumerate(run):
            prefix.append(prefix[-1] + power * (times[i + 1] - times[i]))

        def integral(t):
            i = bisect_right(times, min(t, times[-1])) - 1
            return prefix[i] + run[i][1] * (t - times[i]) if i < len(run) else prefix[i]

        # Both edges matter for irregularly spaced streams. Integral evaluation is O(log n).
        for start in (*times, *(t - window_s for t in times)):
            if 0 <= start <= limit:
                mean = (integral(start + window_s) - integral(start)) / window_s
                best = max(best or (mean, -(origin + start)), (mean, -(origin + start)))
    return None if best is None else {"watts": best[0], "start_s": -best[1], "window_s": window_s}


def build_durability(ride: Mapping[str, Any] | Sequence[Mapping[str, Any]], *, max_gap_s: float = MAX_GAP_S) -> dict[str, Any]:
    """Use full-ride power at 0 kJ and only observed crossings for positive thresholds."""
    if not math.isfinite(max_gap_s) or max_gap_s <= 0:
        raise ValueError("max_gap_s must be finite and positive")
    samples = ride.get("samples", []) if isinstance(ride, Mapping) else ride
    ordered = sorted(((t, _p(row), _energy(row)) for row in samples if (t := _t(row)) is not None), key=lambda row: row[0])
    threshold_rows = {}
    for threshold in ENERGY_THRESHOLDS_KJ:
        crossing = 0 if threshold == 0 else next((i for i, (_, _, energy) in enumerate(ordered)
                                                 if energy is not None and energy >= threshold), None)
        eligible = [(t, p) for t, p, _ in ordered[crossing:]] if crossing is not None else []
        threshold_rows[str(int(threshold))] = {
            "energy_kj": threshold, "status": "ok" if crossing is not None else "not_reached",
            "best_5min": _continuous_best(eligible, 300, max_gap_s),
            "best_20min": _continuous_best(eligible, 1200, max_gap_s),
        }
    return {"algorithm": ALGORITHM, "version": ALGORITHM, "evidence_level": EVIDENCE_LEVEL,
            "units": {"power": "W", "energy": "kJ", "duration": "s"},
            "gap_rule_s": max_gap_s, "continuous_only": True, "thresholds": threshold_rows}


def build_retained_power_ratios(rides: Iterable[Mapping[str, Any]], *, as_of: date | None = None,
                                window_days: int = 90, min_samples: int = 5) -> dict[str, Any]:
    """Average per-ride 2000/0-kJ ratios for each window, with an inclusive local date gate."""
    if window_days <= 0 or min_samples <= 0:
        raise ValueError("window_days and min_samples must be positive")
    end = as_of or today_hkt()
    start = end - timedelta(days=window_days - 1)
    labels = ("best_5min", "best_20min")
    parsed = {label: [] for label in labels}
    for ride in rides:
        try:
            day = date.fromisoformat(str(ride["date"])[:10])
        except (KeyError, TypeError, ValueError):
            continue
        if not start <= day <= end:
            continue
        data = ride.get("durability", ride)
        thresholds = data.get("thresholds", {}) if isinstance(data, Mapping) else {}
        if not isinstance(thresholds, Mapping):
            continue
        zero, late = thresholds.get("0"), thresholds.get("2000")
        for label in labels:
            a = zero.get(label) if isinstance(zero, Mapping) else None
            b = late.get(label) if isinstance(late, Mapping) else None
            a_w = _num(a.get("watts")) if isinstance(a, Mapping) else None
            b_w = _num(b.get("watts")) if isinstance(b, Mapping) else None
            if a_w is not None and a_w > 0 and b_w is not None and 0 <= b_w <= a_w + 1e-9:
                parsed[label].append(min(1.0, b_w / a_w))
    series = [{"window": label, "sample_n": len(values),
               "ratio": sum(values) / len(values) if len(values) >= min_samples else None,
               "status": "ok" if len(values) >= min_samples else "sample_gate"}
              for label, values in parsed.items()]
    return {"algorithm": ALGORITHM, "evidence_level": EVIDENCE_LEVEL, "window_days": window_days,
            "as_of": end.isoformat(), "min_samples": min_samples, "series": series}


cycling_durability = build_durability
retained_power_ratios = build_retained_power_ratios


def register_durability_routes(app: Any, connection: Any, read_auth: list) -> None:
    """Standalone read endpoint; the parent supplies the derived-table writer."""
    from fastapi import HTTPException, Query

    if not read_auth:
        raise ValueError("durability_authentication_required")

    @app.get("/api/analytics/durability", dependencies=read_auth)
    def durability(days: int = Query(90, ge=1, le=3660)) -> dict[str, Any]:
        end = today_hkt()
        start = end - timedelta(days=days - 1)
        try:
            rows = connection.execute("SELECT date_local, result_json FROM derived_ride_durability "
                                      "WHERE date_local BETWEEN ? AND ? ORDER BY date_local, result_json", (start.isoformat(), end.isoformat())).fetchall()
            items = [{"date": row[0], "result": json.loads(row[1])} for row in rows]
        except (sqlite3.OperationalError, TypeError, ValueError) as exc:
            raise HTTPException(status_code=503, detail="durability_not_computed") from exc
        return {"algorithm": ALGORITHM, "evidence_level": EVIDENCE_LEVEL, "window_days": days,
                "items": items, "retained_power": build_retained_power_ratios(
                    ({"date": item["date"], "durability": item["result"]} for item in items), as_of=end, window_days=days)}



def rebuild_durability(connection, sessions, today):
    """Materialize a bounded, independently rebuildable canonical-ride view."""
    from .l2 import choose_axis, stream_index, sport_of, _epoch
    from ..reconcile import SOURCE_PRIORITY
    from collections import defaultdict
    start = today - timedelta(days=89)
    connection.execute("CREATE TABLE IF NOT EXISTS derived_ride_durability("
                       "activity_id INTEGER PRIMARY KEY,date_local TEXT NOT NULL,result_json TEXT NOT NULL)")
    connection.execute("DELETE FROM derived_ride_durability")
    meta = stream_index(connection)
    members = defaultdict(list)
    for group, aid, source in connection.execute("SELECT m.group_id,a.id,a.source_system FROM canonical_activity_members m JOIN activities a ON a.id=m.activity_id"):
        members[group].append((aid,source))
    total = 0
    for session in sessions:
        day = session['date_local']
        if not start.isoformat() <= day <= today.isoformat() or sport_of(session.get('activity_type')) != 'ride':
            continue
        aid = session['activity_id']
        candidates = members.get(session['group_id'], [(aid, session['source_system'])])
        for other, _ in sorted(candidates, key=lambda v:(SOURCE_PRIORITY.get(v[1],9),v[0])):
            axis = choose_axis(meta.get(other, []))
            if not axis or 'power' not in axis[1]:
                continue
            try:
                time, power = [json.loads(connection.execute("SELECT values_json FROM activity_streams WHERE id=?", (axis[1][k],)).fetchone()[0]) for k in ('time','power')]
                if not isinstance(time,list) or not isinstance(power,list) or len(time) != len(power):
                    continue
                samples = []
                energy = 0.0
                previous = None
                for t, w in sorted(((_epoch(t), w) for t, w in zip(time, power)), key=lambda x: x[0] or 0):
                    if t is None or not math.isfinite(t):
                        previous = None
                        continue
                    p = _p({'power_w': w})
                    if previous is not None and p is not None and 0 < t - previous[0] <= MAX_GAP_S:
                        energy += (t - previous[0]) * previous[1] / 1000
                    samples.append({'timestamp': t, 'power_w': p, 'cumulative_energy_kj': energy})
                    previous = (t, p) if p is not None else None
                result = build_durability({'activity_id': aid, 'samples': samples})
            except (TypeError, ValueError, OverflowError):
                continue
            connection.execute("INSERT INTO derived_ride_durability VALUES(?,?,?)", (aid,day,json.dumps(result,allow_nan=False)))
            total += 1
            break
    return {"rides":total,"algorithm":ALGORITHM,"evidence_level":EVIDENCE_LEVEL}

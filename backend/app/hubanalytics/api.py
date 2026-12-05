"""Read-only analytics endpoints. They only read the derived_* tables written by jobs.py."""
from __future__ import annotations

import json
import sqlite3
from typing import Any

from fastapi import FastAPI, HTTPException, Query

from .core import BASELINE_ALGORITHM, LOAD_ALGORITHM
from .api_l2 import latest_run_row, register_l2_routes
from .jobs import BASELINE_METRICS

ALGORITHMS = {
    LOAD_ALGORITHM: {
        "description": "Banister TRIMP per session from average heart rate; CTL/ATL as 42/7-day exponentially weighted load; TSB = CTL - ATL at the start of the day.",
        "evidence_level": "peer_reviewed_method",
        "references": ["Banister EW (1991) Modeling elite athletic performance", "Morton RH, Fitz-Clarke JR, Banister EW (1990) J Appl Physiol 69:1171-1177"],
        "caveats": ["HRrest and HRmax are estimated from your own data (see params)",
                    "k = 1.92 is the coefficient published for men; set k = 1.67 if that fits you better",
                    "sessions without average heart rate contribute no load",
                    "values are on the TRIMP scale and are not comparable with power-based TSS or intervals.icu load"],
    },
    BASELINE_ALGORITHM: {
        "description": "ln-transformed daily value; 7-day rolling mean compared with the median and MAD of the 28-day window that ends 7 days earlier; band = 0.5 x 1.4826 x MAD.",
        "evidence_level": "peer_reviewed_method",
        "references": ["Plews DJ et al. (2012) Eur J Appl Physiol 112:3729-3741", "Buchheit M (2014) Front Physiol 5:73"],
        "caveats": ["position only (above / within / below the personal band); not a diagnosis",
                    "each metric and source has its own baseline; sources are never pooled"],
    },
}


def _latest_run(connection: sqlite3.Connection) -> dict[str, Any] | None:
    row = latest_run_row(connection, "hubanalytics")
    if not row:
        return None
    return {"computed_at": row[0], "params": json.loads(row[1]), "summary": json.loads(row[2])}


def register_analytics_routes(app: FastAPI, connection: sqlite3.Connection, read_auth: list) -> None:
    @app.get("/api/analytics/training-load", dependencies=read_auth)
    def training_load(days: int = Query(120, ge=1, le=3660),
                      include_ef_trend: bool = Query(False)) -> dict[str, Any]:
        run = _latest_run(connection)
        if run is None:
            raise HTTPException(status_code=503, detail="analytics_not_computed")
        rows = connection.execute(
            "SELECT date_local, sessions, sessions_with_load, trimp, ctl, atl, tsb FROM derived_daily_load"
            " ORDER BY date_local DESC LIMIT ?", (days,)).fetchall()
        items = [{"date": r[0], "sessions": r[1], "sessions_with_load": r[2], "trimp": round(r[3], 1),
                  "ctl": round(r[4], 1), "atl": round(r[5], 1), "tsb": round(r[6], 1)} for r in reversed(rows)]
        result = {"algorithm": LOAD_ALGORITHM, **ALGORITHMS[LOAD_ALGORITHM], "computed_at": run["computed_at"],
                  "params": run["params"]["load"], "summary": run["summary"], "items": items}
        if include_ef_trend:
            from .ef_trend import build_ef_trend

            result["ef_trend"] = build_ef_trend(connection, [item["date"] for item in items])
        return result

    @app.get("/api/analytics/baselines", dependencies=read_auth)
    def baselines(metric: str = Query("restingHR"), days: int = Query(90, ge=1, le=3660)) -> dict[str, Any]:
        sources = [s for m, s in BASELINE_METRICS if m == metric]
        if not sources:
            raise HTTPException(status_code=422, detail="unsupported_metric")
        run = _latest_run(connection)
        if run is None:
            raise HTTPException(status_code=503, detail="analytics_not_computed")
        rows = connection.execute(
            "SELECT source_system, date_local, value, rolling7_mean_ln, baseline_median_ln, baseline_n, recent_n, z7, state"
            " FROM derived_daily_baseline WHERE metric=? AND source_system=(SELECT source_system FROM derived_daily_baseline WHERE metric=? ORDER BY source_system='healthkit_apple' DESC LIMIT 1)"
            " ORDER BY date_local DESC LIMIT ?", (metric, metric, days)).fetchall()
        items = [{"source_system": r[0], "date": r[1], "value": r[2], "baseline_n": r[5], "recent_n": r[6],
                  "z7": None if r[7] is None else round(r[7], 2), "state": r[8]} for r in reversed(rows)]
        latest = items[-1] if items else None
        return {"algorithm": BASELINE_ALGORITHM, **ALGORITHMS[BASELINE_ALGORITHM], "metric": metric,
                "computed_at": run["computed_at"], "params": run["params"]["baseline"],
                "latest": latest, "items": items}

    register_l2_routes(app, connection, read_auth)

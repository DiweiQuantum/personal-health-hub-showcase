"""Build the aggregate-only context the AI coach may send to a third-party LLM.

Only derived, aggregated figures leave the hub: training-load summaries, personal
baseline positions, session counts by type and data freshness. Never raw samples,
GPS, activity names, device identifiers, or per-sample values. Every block carries
its evidence level so the prompt can scale its wording.
"""
from __future__ import annotations

import json
import sqlite3
from collections import Counter
from datetime import date, timedelta
from typing import Any

from ..checkin import today_hkt
from .training import EVIDENCE, TRAINING_ADVICE_VERSION, training_snapshot

CONTEXT_VERSION = "coach-context-v2"


def _rows(connection: sqlite3.Connection, sql: str, args: tuple = ()) -> list[tuple]:
    try:
        return connection.execute(sql, args).fetchall()
    except sqlite3.OperationalError:
        return []


def build_context(connection: sqlite3.Connection, today: date | None = None, *, include_training: bool = True) -> dict[str, Any]:
    today = today or today_hkt()
    load = _rows(connection, "SELECT date_local, sessions, trimp, ctl, atl, tsb FROM derived_daily_load"
                             " WHERE date_local <= ? ORDER BY date_local DESC LIMIT 90", (today.isoformat(),))
    load = list(reversed(load))
    context: dict[str, Any] = {"context_version": CONTEXT_VERSION, "as_of": today.isoformat(), "blocks": []}

    if load:
        latest = load[-1]
        def window(days: int) -> list[tuple]:
            cutoff = (today - timedelta(days=days - 1)).isoformat()
            return [r for r in load if r[0] >= cutoff]
        weeks = []
        for w in range(4):
            end = today - timedelta(days=7 * w)
            start = end - timedelta(days=6)
            rows = [r for r in load if start.isoformat() <= r[0] <= end.isoformat()]
            weeks.append({"week_ending": end.isoformat(), "sessions": sum(r[1] for r in rows),
                          "trimp": round(sum(r[2] for r in rows), 0)})
        ctl_28 = window(28)
        context["blocks"].append({
            "name": "training_load", "evidence_level": "peer_reviewed_method", "algorithm": "banister-trimp-ewma-v1",
            "units": "TRIMP (heart-rate based); not comparable with power TSS",
            "latest": {"date": latest[0], "ctl": round(latest[3], 1), "atl": round(latest[4], 1), "tsb": round(latest[5], 1)},
            "ctl_28_days_ago": round(ctl_28[0][3], 1) if ctl_28 else None,
            "weekly": list(reversed(weeks)),
        })

    sessions = _rows(connection, "SELECT date_local, sessions FROM derived_daily_load WHERE sessions > 0 AND date_local <= ?"
                                 " ORDER BY date_local DESC LIMIT 1", (today.isoformat(),))
    last_session = sessions[0][0] if sessions else None
    types: Counter = Counter()
    for (activity_type,) in _rows(connection,
                                  "SELECT a.activity_type FROM activities a JOIN canonical_activity_members m ON m.activity_id = a.id"
                                  " WHERE a.start_time_local >= ? AND a.start_time_local < ? GROUP BY m.group_id",
                                  ((today - timedelta(days=27)).isoformat(), (today + timedelta(days=1)).isoformat())):
        types[str(activity_type).lower()] += 1
    context["blocks"].append({"name": "recent_sessions", "evidence_level": "observed_count",
                              "last_session_date": last_session, "sessions_last_28_days_by_type": dict(types.most_common(8))})

    for metric in ("restingHR", "hrvSDNN", "sleepSecs"):
        row = _rows(connection, "SELECT date_local, state, z7, baseline_n, recent_n FROM derived_daily_baseline"
                                " WHERE metric=? AND source_system=(SELECT source_system FROM derived_daily_baseline WHERE metric=? ORDER BY source_system='healthkit_apple' DESC LIMIT 1) AND date_local <= ? ORDER BY date_local DESC LIMIT 1", (metric, metric, today.isoformat()))
        if not row:
            continue
        d, state, z7, n, recent_n = row[0]
        age = (today - date.fromisoformat(d)).days
        context["blocks"].append({
            "name": f"baseline_{metric}", "evidence_level": "peer_reviewed_method", "algorithm": "ln-median-mad-7v28-v1",
            "latest_date": d, "days_since_latest": age, "position": state,
            "z7": None if z7 is None else round(z7, 1), "baseline_days": n, "recent_days": recent_n,
            "stale": age > 3,
        })

    # upload batches, not samples: counting the raw sample table is a full scan of a multi-GB table
    raw = _rows(connection, "SELECT COUNT(*), MAX(committed_at) FROM healthkit_raw_batches")
    batches = raw[0][0] if raw else 0
    context["blocks"].append({"name": "data_coverage", "evidence_level": "observed_count",
                              "healthkit_upload_batches": batches,
                              "healthkit_latest_upload": raw[0][1] if raw else None,
                              "note": None if batches else "No Apple Health upload from the iPhone has reached the hub yet."})
    if include_training:
        settings, inputs, advice = training_snapshot(connection, today)
        context["blocks"].append({"name": "training_advice_inputs", "evidence_level": EVIDENCE,
                                  "algorithm": TRAINING_ADVICE_VERSION, "settings": settings,
                                  "data": inputs, "advice": advice})
    return context


def context_digest(context: dict[str, Any]) -> str:
    import hashlib
    return hashlib.sha256(json.dumps(context, sort_keys=True).encode()).hexdigest()

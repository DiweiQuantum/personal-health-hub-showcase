"""Weekly candidate views; P3 targets and actuals must use the same unit."""
from collections import defaultdict
from datetime import date, timedelta
import json
import math
import os
import sqlite3
from statistics import median

from fastapi import Query
from ..checkin import today_hkt
from .heart_zones import running_threshold
from .load import ALGORITHM_VERSION

EVIDENCE = 'custom_unvalidated'


def candidates_enabled() -> bool:
    return os.environ.get('PERSONAL_HEALTH_HUB_ENABLE_ANALYTICS_CANDIDATES', '').lower() in {'1', 'true', 'yes'}


def complete_weeks(today, n):
    monday = today - timedelta(days=today.weekday())
    return [monday - timedelta(weeks=i) for i in range(n, 0, -1)]


def p3_week_targets(connection, *, history=None):
    """Resolve dated P3 targets, optionally from an injected plan history.

    ``history`` is useful for isolated callers and staging replay: it may be a
    decoded plan mapping or a sequence of dated plan mappings. When omitted,
    the latest persisted plan is read from SQLite. For each week, pick the
    most recent plan issued no later than the end of that week.
    """
    try:
        if history is None:
            has_history = connection.execute("SELECT 1 FROM sqlite_master WHERE name='training_plan_history'").fetchone()
            sql = ('SELECT summary_json FROM training_plan_history ORDER BY issued' if has_history
                   else 'SELECT summary_json FROM training_plan_state WHERE id=1')
            plans = [json.loads(row[0]) for row in connection.execute(sql)]
        elif isinstance(history, dict):
            plans = [history]
        else:
            plans = history
        plans = [(date.fromisoformat(plan['today']), plan) for plan in plans if isinstance(plan, dict) and plan.get('today')]
        targets = {}
        for issued, payload in sorted(plans, key=lambda item: item[0]):
            for entry in payload.get('weeks', []):
                if not isinstance(entry, dict) or not isinstance(entry.get('week_start'), str):
                    continue
                week = date.fromisoformat(entry['week_start'])
                value = entry.get('target_trimp')
                if week.weekday() == 0 and issued <= week + timedelta(days=6) and (
                    isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value) and value > 0
                ):
                    targets[week] = value
        return targets
    except (sqlite3.OperationalError, TypeError, ValueError, KeyError, AttributeError, json.JSONDecodeError):
        return {}


def build_consistency(connection, today, target_trimp_by_week=None):
    """A later weekly-review integration can pass dated targets from P3's plan.

    Current P3 exposes ΔCTL rather than weekly load; compare using legacy TRIMP,
    the same scale as training_plan.target_trimp, never TSS or ΔCTL.
    """
    weeks = complete_weeks(today, 20)
    by = defaultdict(lambda: [0, 0.0, 0, 0])
    for day, n, load, scored in connection.execute('SELECT date_local,sessions,trimp,sessions_with_load FROM derived_daily_load WHERE date_local>=? AND date_local<?',
                                           (str(weeks[0]), str(weeks[-1]+timedelta(weeks=1)))):
        d = date.fromisoformat(day); m = d - timedelta(days=d.weekday())
        by[m][0] += n; by[m][1] += load or 0; by[m][2] += int(n == scored); by[m][3] += 1
    items = []
    for i, week in enumerate(weeks[8:], 8):
        n, load, covered, days = by[week]
        prior = [by[w][1] for w in weeks[i-8:i] if by[w][2] == 7]
        target = (target_trimp_by_week or {}).get(week)
        source = 'p3' if target is not None else 'prior_8wk_median'
        if target is None and len(prior) == 8:
            target = median(prior)
        assessed = covered == 7 and target is not None and target > 0
        items.append({'week': str(week),'sessions': n if days == 7 else None,
                      'load': load if covered == 7 else None,'target':target,'target_source':source,
                      'met': n > 0 and load >= .8*target if assessed else None,
                      'gap': n == 0 if days == 7 else None})
    evaluated = [w for w in items if w['met'] is not None]
    streak = 0
    for w in reversed(items):
        if not w['met']:
            break
        streak += 1
    return {'algorithm':'weekly-consistency-v1','evidence_level':EVIDENCE,'unit':'TRIMP','weeks':items,
            'streak':streak,'assessed_weeks':len(evaluated),'met_rate':sum(w['met'] for w in evaluated)/len(evaluated) if evaluated else None,
            'gap_weeks':sum(w['gap'] is True for w in items)}


def build_multisport(connection, today, weeks=12, *, include_threshold=True):
    dates = complete_weeks(today, weeks)
    by = {w:{} for w in dates}
    for day, blob in connection.execute('SELECT date_local,load_by_sport_json FROM derived_daily_load_candidate WHERE date_local>=? AND date_local<?',
                                        (str(dates[0]), str(dates[-1]+timedelta(weeks=1)))):
        d = date.fromisoformat(day); m = d - timedelta(days=d.weekday())
        for sport, item in json.loads(blob).items():
            into = by[m].setdefault(sport, {'tss_points':None,'sessions':0,'unscored_sessions':0})
            into['sessions'] += item['sessions']
            into['unscored_sessions'] += item.get('unscored_sessions', 0)
            if item['tss_points'] is not None:
                into['tss_points'] = (into['tss_points'] or 0) + item['tss_points']
    return {'algorithm':ALGORITHM_VERSION,'evidence_level':EVIDENCE,'unit':'TSS',
            'weeks':[{'week':str(w),'sports':sports} for w,sports in by.items()],
            'running_threshold':running_threshold(connection,today) if include_threshold else None}


def register_weekly_load_routes(app, connection, read_auth):
    @app.get('/api/analytics/consistency', dependencies=read_auth)
    def consistency():
        return build_consistency(connection, today_hkt(), p3_week_targets(connection))

    @app.get('/api/analytics/multisport', dependencies=read_auth)
    def multisport(weeks: int = Query(12,ge=1,le=52)):
        return build_multisport(connection, today_hkt(), weeks)

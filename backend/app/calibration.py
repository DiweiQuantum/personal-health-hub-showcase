"""Descriptive, unvalidated correlations of check-ins and persisted v2 scores."""
import math
import random
from datetime import date, timedelta

from .hubanalytics.scores import SCORES_ALGORITHM, SCORES_V2_TABLE

MIN_PAIRS = 21
METRICS = ('recovery', 'sleep', 'load')


def _ranks(values):
    ordered = sorted(range(len(values)), key=values.__getitem__)
    ranks = [0.0] * len(values)
    i = 0
    while i < len(ordered):
        j = i + 1
        while j < len(ordered) and values[ordered[j]] == values[ordered[i]]:
            j += 1
        for k in range(i, j):
            ranks[ordered[k]] = (i + j - 1) / 2
        i = j
    return ranks


def spearman(xs, ys):
    if len(xs) != len(ys) or not xs:
        return None
    a, b = _ranks(xs), _ranks(ys)
    am, bm = sum(a)/len(a), sum(b)/len(b)
    aa = sum((x-am)**2 for x in a)
    bb = sum((y-bm)**2 for y in b)
    if not aa or not bb:
        return None
    return sum((x-am)*(y-bm) for x,y in zip(a,b)) / math.sqrt(aa*bb)


def _estimate(pairs, seed):
    n = len(pairs)
    result = {'n': n, 'rho': None, 'ci95': None, 'status': '不足以校准' if n < MIN_PAIRS else '未验证'}
    if n < MIN_PAIRS:
        return result
    rho = spearman([x for x, _ in pairs], [y for _, y in pairs])
    if rho is None:
        return result
    result['rho'] = round(rho, 4)
    rng = random.Random(seed)
    samples = []
    for _ in range(500):
        sample = [pairs[rng.randrange(n)] for _ in range(n)]
        r = spearman([x for x, _ in sample], [y for _, y in sample])
        if r is not None:
            samples.append(r)
    if samples:
        samples.sort()
        def percentile(p):
            i = (len(samples)-1)*p
            lo = int(i); hi = min(lo+1, len(samples)-1)
            return round(samples[lo]*(hi-i) + samples[hi]*(i-lo), 4) if hi != lo else round(samples[lo], 4)
        result['ci95'] = [percentile(.025), percentile(.975)]
    return result


def calibration_report(connection, today, days=365):
    if not 1 <= days <= 365:
        raise ValueError('days must be 1..365')
    end = today if isinstance(today, date) else date.fromisoformat(today)
    start = end - timedelta(days=days-1)
    tables = {r[0] for r in connection.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    checkins = []
    if 'subjective_checkin' in tables:
        checkins = connection.execute(
            'SELECT date_local, feel FROM subjective_checkin WHERE date_local BETWEEN ? AND ? ORDER BY date_local',
            (start.isoformat(), end.isoformat()),
        ).fetchall()
    scores = {}
    if SCORES_V2_TABLE in tables:
        rows = connection.execute(f'SELECT date_local, score, value FROM {SCORES_V2_TABLE} WHERE date_local BETWEEN ? AND ? AND algorithm_version=? AND value IS NOT NULL', ((start-timedelta(days=1)).isoformat(), end.isoformat(), SCORES_ALGORITHM))
        scores = {(d, metric): value for d, metric, value in rows}
    results = {}
    for metric in METRICS:
        results[metric] = {}
        for lag in (0, 1):
            pairs = []
            for day, feel in checkins:
                score_day = (date.fromisoformat(day)-timedelta(days=lag)).isoformat()
                value = scores.get((score_day, metric))
                if value is not None and math.isfinite(value):
                    pairs.append((value, feel))
            results[metric][str(lag)] = _estimate(pairs, 100 + METRICS.index(metric)*2 + lag)
    return {'days': days, 'through': end.isoformat(), 'checkin_days': len(checkins),
            'status': '未验证' if any(pair['n'] >= MIN_PAIRS for lags in results.values() for pair in lags.values()) else '不足以校准',
            'score_table_available': SCORES_V2_TABLE in tables,
            'note': '比较已存储的每日分数，不代表当晚实时快照；仅描述关联，未经验证。', 'metrics': results}

"""Rebuildable ride-route membership, masked track cache, and route comparisons."""
from __future__ import annotations

import json
import math
import os
import sqlite3
from collections import defaultdict
from functools import lru_cache
from statistics import fmean, median

from ..reconcile import SOURCE_PRIORITY, UNTRUSTED_LOCAL, _effective_times, canonical_activities
from .route_geometry import (METRICS, START_TOLERANCE_M, STREAM_NAMES, RouteShape, as_stream, distance,
                             finite, masked_track, parse_tracks, track_length)
from .scores import EVIDENCE, read_score_rows

ALGORITHM = 'ride-routes-v2'
DEFAULT_MASK_M = 200.0
RIDE_TYPES = ('cycling', 'road_biking', 'ride')
MAP_URL = '/api/maps/basemap.pmtiles'
DDL = (
    "CREATE TABLE IF NOT EXISTS routes (id INTEGER PRIMARY KEY, distance_m REAL NOT NULL, algorithm_version TEXT NOT NULL)",
    "CREATE TABLE IF NOT EXISTS route_members (activity_id INTEGER PRIMARY KEY, route_id INTEGER NOT NULL REFERENCES routes(id),"
    " track_activity_id INTEGER NOT NULL, group_id INTEGER, date_local TEXT, start_time_utc TEXT, duration_s REAL,"
    " distance_m REAL, avg_power_w REAL, np_w REAL, avg_hr_bpm REAL, temperature_c REAL)",
    "CREATE INDEX IF NOT EXISTS route_members_route ON route_members(route_id, date_local DESC, start_time_utc DESC)",
    "CREATE TABLE IF NOT EXISTS route_activity_aliases (activity_id INTEGER PRIMARY KEY, member_activity_id INTEGER NOT NULL"
    " REFERENCES route_members(activity_id))",
    "CREATE TABLE IF NOT EXISTS route_track_cache (activity_id INTEGER PRIMARY KEY, mask_m REAL NOT NULL,"
    " algorithm_version TEXT NOT NULL, segments_json TEXT NOT NULL)",
)


def configured_mask_m():
    raw = os.environ.get('PERSONAL_HEALTH_HUB_TRACK_MASK_M')
    return DEFAULT_MASK_M if raw is None else mask_value(float(raw))


def mask_value(value):
    if not math.isfinite(value) or not 0 <= value <= 50_000:
        raise ValueError('invalid_track_mask_m')
    return float(value)


def ensure_route_tables(connection):
    """Idempotent DDL; no commit (caller owns transaction)."""
    for statement in DDL:
        connection.execute(statement)


def _query(connection, names, aid):
    placeholders = ','.join('?' for _ in names)
    return connection.execute(
        f'SELECT lower(stream_name), unit, time_basis, values_json, source_payload_id FROM activity_streams'
        f' WHERE activity_id=? AND lower(stream_name) IN ({placeholders}) ORDER BY id DESC', (aid, *names))


def load_track(connection, aid):
    return parse_tracks(as_stream(r) for r in _query(connection, sorted(STREAM_NAMES), aid))


def _temperature(connection, ids):
    for aid in ids:
        for row in _query(connection, ('temperature', 'ambient_temperature', 'temp'), aid):
            stream = as_stream(row)
            if not stream:
                continue
            unit = stream.unit.strip().casefold()
            if unit in {'c', '°c', 'celsius', 'degc'} or (unit == 'provider' and stream.name == 'temperature'):
                values = (finite(x, -50, 65) for x in stream.values)
            elif unit in {'f', '°f', 'fahrenheit', 'degf'}:
                values = (None if finite(x, -58, 149) is None else (x - 32) * 5 / 9 for x in stream.values)
            else:
                continue
            clean = [x for x in values if x is not None]
            if clean:
                return fmean(clean)
    return None


def _read_dicts(connection, sql, params=()):
    cursor = connection.execute(sql, params)
    keys = tuple(d[0] for d in cursor.description)
    return [dict(zip(keys, row)) for row in cursor]


def _session_key(row):
    # Match canonical_activities' buckets, not physical group IDs: the legacy
    # review-required records can store the same component in multiple groups.
    if row['group_status'] == 'review_required':
        component = json.loads(row['evidence_json'] or '{}').get('ambiguous_component')
        if component:
            return ('component', tuple(sorted(component)))
    if row['group_id'] is not None:
        return ('group', row['group_id'])
    return ('activity', row['id'])


def _ride_sources(connection):
    rows = _read_dicts(connection, 'SELECT a.*, m.group_id, g.status AS group_status, g.evidence_json FROM activities a'
                       ' LEFT JOIN canonical_activity_members m ON m.activity_id=a.id'
                       ' LEFT JOIN canonical_activity_groups g ON g.id=m.group_id'
                       ' WHERE lower(trim(a.activity_type)) IN (?,?,?) ORDER BY a.id', RIDE_TYPES)
    gps_ids = {r[0] for r in connection.execute(
        "SELECT DISTINCT activity_id FROM activity_streams WHERE lower(stream_name) IN ('position_lat','latitude','latlng')")}
    groups = defaultdict(list)
    for row in rows:
        groups[_session_key(row)].append(row)
    # Preserve normal canonical summary/identity when it is one of the eligible ride types.
    # canonical_activities changes row_factory; preserve the caller's settings.
    factory = connection.row_factory
    try:
        canonical = {r['activity_id']: r for r in canonical_activities(connection)}
    finally:
        connection.row_factory = factory
    for rides in groups.values():
        choices = [r for r in rides if r['id'] in gps_ids]
        if not choices:
            continue
        choices.sort(key=lambda r: (SOURCE_PRIORITY.get(r['source_system'], 9), r['id']))
        summary = next((canonical[r['id']] for r in rides if r['id'] in canonical), None)
        if summary is None:
            best = choices[0]
            day, time, _ = _effective_times(best, local_trusted=best['source_system'] not in UNTRUSTED_LOCAL)
            summary = {**best, 'activity_id': best['id'], 'date_local': day, 'start_time_utc': time}
        yield summary, rides, [r['id'] for r in choices]


def rebuild_routes(connection, *, output=None, mask_m=None):
    """Read source and atomically replace only derived P2 tables; safe to run repeatedly.

    `output` may be a separate SQLite connection (e.g. audit into RAM, read-only source).
    For normal integration pass a dedicated writer with no pending transaction. Readers
    keep seeing the previous committed snapshot until the rebuild completes.
    """
    if output is None:
        output = connection
    mask_m = configured_mask_m() if mask_m is None else mask_value(mask_m)
    if output.in_transaction:
        raise ValueError('route_rebuild_requires_idle_writer')
    representatives = []

    @lru_cache(maxsize=8)
    def shape(aid):
        return RouteShape(load_track(connection, aid))

    with output:
        # Acquire the transaction before scanning input when rebuilding in-place.
        output.execute('BEGIN IMMEDIATE')
        ensure_route_tables(output)
        for table in ('route_activity_aliases', 'route_track_cache', 'route_members', 'routes'):
            output.execute(f'DELETE FROM {table}')
        sources = sorted(_ride_sources(connection), key=lambda item: item[0]['activity_id'])
        for summary, rides, choices in sources:
            for track_id in choices:
                parts = load_track(connection, track_id)
                if parts:
                    break
            else:
                continue
            aid = summary['activity_id']
            start, end = parts[0][0], parts[-1][-1]
            route_id = next((rid for rid, ref_id, a, b in representatives
                             if distance(a, start) <= START_TOLERANCE_M and distance(b, end) <= START_TOLERANCE_M
                             and shape(ref_id).matches(parts)), None)
            if route_id is None:
                route_id = aid
                representatives.append((route_id, track_id, start, end))
                output.execute('INSERT INTO routes VALUES (?,?,?)', (route_id, track_length(parts), ALGORITHM))
            temp = _temperature(connection, tuple(dict.fromkeys((track_id, aid, *(r['id'] for r in rides)))))
            output.execute('INSERT INTO route_members VALUES (?,?,?,?,?,?,?,?,?,?,?,?)',
                           (aid, route_id, track_id, summary['group_id'], summary['date_local'], summary['start_time_utc'],
                            *(finite(summary.get(k), 0) for k in ('duration_s', 'distance_m', 'average_power_w',
                                                                  'normalized_power_w', 'average_hr_bpm')), temp))
            output.executemany('INSERT INTO route_activity_aliases VALUES (?,?)', ((r['id'], aid) for r in rides))
            segments = masked_track(parts, mask_m)
            output.execute('INSERT INTO route_track_cache VALUES (?,?,?,?)',
                           (aid, mask_m, ALGORITHM, json.dumps(segments, separators=(',', ':'), allow_nan=False)))
        return aggregate_routes(output)


def aggregate_routes(connection):
    """Value-only audit; never output IDs, location, dates, or activity details."""
    return {
        'route_count': connection.execute('SELECT count(*) FROM routes').fetchone()[0],
        'top_five': [{'rides': r[0], 'distance_km': round(r[1] / 1000, 1)} for r in connection.execute(
            'SELECT count(*), r.distance_m FROM routes r JOIN route_members m ON m.route_id=r.id'
            ' GROUP BY r.id ORDER BY count(*) DESC, r.id LIMIT 5')],
    }


def _tables(connection):
    return {r[0] for r in connection.execute("SELECT name FROM sqlite_master WHERE type='table'")}


def track_payload(connection, activity_id, mask_m):
    activity = connection.execute('SELECT activity_type FROM activities WHERE id=?', (activity_id,)).fetchone()
    if activity is None:
        return None
    data = {'activity_id': activity_id, 'member_activity_id': None, 'route_id': None, 'mask_m': mask_m,
            'algorithm_version': ALGORITHM, 'evidence_level': EVIDENCE, 'segments': [],
            'point_fields': ['longitude', 'latitude', *METRICS], 'reason': None}
    if str(activity[0]).strip().lower() not in RIDE_TYPES:
        return {**data, 'reason': 'not_supported_ride_type'}
    if 'route_track_cache' not in _tables(connection):
        return {**data, 'reason': 'routes_not_built'}
    row = connection.execute('SELECT m.activity_id, m.route_id, c.segments_json FROM route_activity_aliases a'
                             ' JOIN route_members m ON m.activity_id=a.member_activity_id'
                             ' JOIN routes r ON r.id=m.route_id AND r.algorithm_version=?'
                             ' LEFT JOIN route_track_cache c ON c.activity_id=m.activity_id'
                             ' AND c.mask_m=? AND c.algorithm_version=? WHERE a.activity_id=?',
                             (ALGORITHM, mask_m, ALGORITHM, activity_id)).fetchone()
    if row is None:
        return {**data, 'reason': 'no_track'}
    data.update(member_activity_id=row[0], route_id=row[1])
    if row[2] is None:
        return {**data, 'reason': 'mask_cache_not_current'}
    segments = json.loads(row[2])
    return {**data, 'segments': segments, 'reason': None if segments else 'no_visible_track'}


def _compare(items):
    """Reference strictly earlier rides; three observations including the subject."""
    # Items are newest first: a previous ride never gets compared to its future.
    for i, item in enumerate(items):
        item['comparison'] = None
        if item['date_local'] is None:
            continue
        reference = [r for r in items[i + 1:] if r['date_local'] is not None]
        if len(reference) < 2:
            continue
        values = {}
        for key in ('avg_speed_kmh', 'avg_hr_bpm', 'efficiency_factor'):
            peers = [p[key] for p in reference if p[key] is not None and
                     (key != 'efficiency_factor' or p['ef_method'] == item['ef_method'])]
            if item[key] is not None and len(peers) >= 2:
                center = median(peers)
                delta = item[key] - center
                values[key] = {'n': len(peers), 'median': round(center, 3), 'delta': round(delta, 3),
                               'delta_pct': round(100 * delta / center, 2) if center else None}
        short = []
        if 'avg_speed_kmh' in values and values['avg_speed_kmh']['delta_pct'] is not None:
            pct = round(values['avg_speed_kmh']['delta_pct'], 1)
            short.append(f'均速{("高" if pct > 0 else "低") + f" {abs(pct):g}%" if pct else "持平"}')
        if 'avg_hr_bpm' in values:
            bpm = round(values['avg_hr_bpm']['delta'], 1)
            short.append(f'心率{("高" if bpm > 0 else "低") + f" {abs(bpm):g} bpm" if bpm else "持平"}')
        if values:
            text = f'与此前 {len(reference)} 次同向骑行的中位数相比（各指标仅用有值记录）：' + '，'.join(short) + '。' if short else None
            item['comparison'] = {
                'reference_rides': len(reference), 'metrics': values, 'text': text}


def route_payload(connection, route_id, wake_value_for_date=None):
    tables = _tables(connection)
    if 'routes' not in tables or not connection.execute(
            'SELECT 1 FROM routes WHERE id=? AND algorithm_version=?', (route_id, ALGORITHM)).fetchone():
        return None
    features = 'derived_session_features' in tables
    rows = _read_dicts(connection, 'SELECT m.*' + (
        ', f.avg_hr, f.avg_hr_stream, f.avg_power_w AS feature_power, f.np_w AS feature_np, f.decoupling_pct'
        ' FROM route_members m LEFT JOIN derived_session_features f ON f.activity_id=m.activity_id'
        if features else ' FROM route_members m') + ' WHERE m.route_id=?'
        ' ORDER BY m.date_local DESC, m.start_time_utc DESC, m.activity_id DESC', (route_id,))
    days = {r['date_local'] for r in rows if r['date_local']}
    scores = {d: (finite(value, 0, 100), version) for d, score, value, _, _, _, _, version, _ in
              read_score_rows(connection, min(days), max(days)) if d in days and score == 'recovery'} if days else {}
    tsb = {}
    for source in ('derived_daily_load', 'derived_daily_health'):
        if days and source in tables:
            tsb.update({d: finite(value) for d, value in connection.execute(
                f'SELECT date_local, tsb FROM {source} WHERE date_local BETWEEN ? AND ?', (min(days), max(days)))
                        if d in days and value is not None})
    wake = {day: finite(wake_value_for_date(connection, day), 0, 100) for day in days} if wake_value_for_date else {}
    items = []
    for r in rows:
        day = r['date_local']
        duration = finite(r['duration_s'], 0)
        dist = finite(r['distance_m'], 0)
        speed = finite(dist / duration * 3.6, 0) if duration and dist is not None else None
        power = next((v for k in ('feature_power', 'avg_power_w') if (v := finite(r.get(k), 0, 2500)) is not None), None)
        np = next((v for k in ('feature_np', 'np_w') if (v := finite(r.get(k), 0, 2500)) is not None), None)
        hr = next((v for k in ('avg_hr', 'avg_hr_bpm', 'avg_hr_stream') if (v := finite(r.get(k), 25, 250)) is not None), None)
        ef = basis = unit = None
        if hr and np is not None:
            ef, basis, unit = np / hr, 'np_per_hr', 'W/bpm'
        elif hr and power is None and speed is not None:
            ef, basis, unit = speed / hr, 'speed_per_hr', '(km/h)/bpm'
        recovery, version = scores.get(day, (None, None))
        items.append({'activity_id': r['activity_id'], 'date_local': day, 'duration_s': duration,
                      'avg_speed_kmh': speed, 'avg_power_w': power, 'normalized_power_w': np, 'avg_hr_bpm': hr,
                      'efficiency_factor': ef, 'ef_method': basis, 'ef_unit': unit,
                      'hr_drift_pct': finite(r.get('decoupling_pct')), 'temperature_c': finite(r['temperature_c']),
                      'recovery_score': recovery, 'recovery_algorithm_version': version,
                      'wake_energy': wake.get(day), 'tsb': tsb.get(day)})
    _compare(items)
    return {'route_id': route_id, 'algorithm_version': ALGORITHM, 'evidence_level': EVIDENCE, 'items': items}

import json
import sqlite3
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app.hubanalytics.api_routes import register_route_routes
from app.hubanalytics.route_geometry import (Point, RouteShape, Stream, as_stream, distance, masked_track,
                                             parse_tracks, track_length)
from app.hubanalytics.routes import rebuild_routes, route_payload, track_payload
from app.main import create_app

D = 180 / 2**31
FIELDS = ['longitude', 'latitude', 'power_w', 'heart_rate_bpm', 'speed_mps']
AUTH = {'Authorization': 'Bearer synthetic-read-key'}


def points(start=0, stop=101):
    return [Point(i * .0001, 0, (i, 120, 5)) for i in range(start, stop)]


@pytest.mark.parametrize('format_name', ['fit', 'degrees', 'latlng'])
def test_parse_three_formats_and_sample_colours(format_name):
    xy = [(0.001, 0.002), (0.0011, 0.0022), (0.0012, 0.0021)]  # longitude, latitude
    def stream(name, values, unit='provider'):
        return Stream(name, unit, 'sample_index', values, None)
    if format_name == 'fit':
        streams = [stream('position_lat', [round(y/D) for _, y in xy]),
                   stream('position_long', [round(x/D) for x, _ in xy])]
    elif format_name == 'degrees':
        streams = [stream('latitude', [y for _, y in xy]), stream('longitude', [x for x, _ in xy])]
    else:
        streams = [stream('latlng', [[y,x] for x,y in xy])]
    streams += [stream('power',[101,202,303]), stream('speed',[18,20,25],'km/h')]
    parts = parse_tracks(streams)
    assert len(parts) == 1
    for i, p in enumerate(parts[0]):
        assert (p.lon,p.lat) == pytest.approx(xy[i], abs=D)
    assert parts[0][0].values == (101, None, 5)


def test_gaps_bad_values_misalignment_and_timestamp_backtracking():
    xy = [[0, i * .0001] for i in range(11)]
    xy[2], xy[10] = [None, 0], [0, 181]
    samples = Stream('latlng', 'provider', 'aligned_to_timestamp', xy, 1)
    clock = Stream('timestamp', 's', 'utc_timestamp', [0,1,2,3,4,101,102,99,100,101,102], 1)
    power = Stream('power', 'w', 'aligned_to_timestamp', [200]*11, 2)  # not same payload
    parts = parse_tracks([samples,clock,power])
    assert [len(part) for part in parts] == [2,2,2,3]
    assert all(p.values == (None, None, None) for part in parts for p in part)
    assert not parse_tracks([samples, Stream('timestamp','s','utc_timestamp',[1,2],1)])
    assert not parse_tracks([samples,power])
    assert as_stream(('latlng','provider','sample_index','{malformed',1)) is None


def test_trim_measured_endpoints_cut_colours_and_short_track():
    raw = points()
    seg, = masked_track([raw], 200)
    first, last = Point(*seg[0][:2]), Point(*seg[-1][:2])
    assert distance(first, raw[0]) == pytest.approx(200, abs=.0001)
    assert distance(last, raw[-1]) == pytest.approx(200, abs=.0001)
    assert seg[0][2:] == seg[-1][2:] == [None,None,None]
    assert all(row[2] is None or 17 < row[2] < 83 for row in seg)
    assert 2 < len(seg) < len(raw)  # simplify but preserve samples for segment coloring
    assert not masked_track([points(0, 25)], 200)
    halves = masked_track([raw[:45], raw[60:]], 200)
    assert len(halves) == 2 and halves[0][-1][0] < halves[1][0][0]


def test_direction_and_mutual_coverage_detour():
    raw = points()
    route = RouteShape([raw])
    assert route.matches([[Point(p.lon, 0.00005) for p in raw]])
    assert not route.matches([raw[::-1]])
    detour = list(raw[:18]) + [Point(p.lon, .0009) for p in raw[18:81]] + raw[81:]
    assert not route.matches([detour])
    assert not RouteShape([detour]).matches([raw])
    short_detour = list(raw[:50]) + [Point(raw[50].lon, .0009)] + raw[51:]
    assert not route.matches([short_detour])  # short in samples, not short in traveled length
    # A local small departure spanning much less than 10% may still match.
    small = list(raw[:50]) + [Point(raw[50].lon, .00024)] + raw[51:]
    assert route.matches([small])
    # Geometry subset passes one direction but fails the reciprocal 0.90 threshold.
    assert not route.matches([raw[:29],raw[81:]])


def test_closed_loop_direction():
    corners = [(0,0),(.002,0),(.002,.002),(0,.002),(0,0)]
    loop = [Point(a+(c-a)*i/20,b+(d-b)*i/20) for (a,b),(c,d) in zip(corners,corners[1:]) for i in range(20)]
    loop.append(loop[0])
    assert RouteShape([loop]).matches([loop])
    assert not RouteShape([loop]).matches([loop[::-1]])


def _ridestream(db, aid, raw):
    db.executemany('INSERT INTO activity_streams (activity_id,stream_name,unit,time_basis,values_json) VALUES (?,?,?,?,?)', [
        (aid,'latlng','degrees','sample_index',json.dumps([[p.lat,p.lon] for p in raw])),
        (aid,'watts','W','sample_index',json.dumps([200]*len(raw))),
        (aid,'heartrate','bpm','sample_index',json.dumps([130]*len(raw))),
        (aid,'velocity_smooth','m/s','sample_index',json.dumps([5]*len(raw))),
        (aid,'temp','F','sample_index','[68,null,77]'),
    ])


@pytest.fixture
def hub(tmp_path):
    app = create_app(tmp_path/'fixture.sqlite3', read_token=AUTH['Authorization'].split()[1])
    db = app.state.database.connection
    with db:
        for aid, sport in enumerate(('cycling','road_biking','Ride','cycling','run','cycling','cycling'), 1):
            start = f'2026-01-{aid:02d}T00:00:00Z'
            db.execute('INSERT INTO activities(id,source_system, source_record_id,activity_type,start_time_utc,duration_s,'
                       'distance_m,average_power_w,normalized_power_w,average_hr_bpm) VALUES(?,?,?,?,?,?,?,?,?,?)',
                       (aid,'synthetic',str(aid),sport,start,300+aid*10,1100,160 if aid != 2 else None,
                        170 if aid != 2 else None,100+aid))
            if aid != 7:
                raw = points()[::-1] if aid == 4 else points(0, 23) if aid == 6 else points()
                _ridestream(db, aid, raw)
    return app, db


def register(app, directory, wake=None):
    dep = next(route.dependencies for route in app.routes if route.path == '/api/activities')
    register_route_routes(app, app.state.reader, dep, map_dir=directory, wake_value_for_date=wake)


def test_rebuild_idempotent_dedup_source_and_masks(hub):
    _, db = hub
    assert track_payload(db,1,200)['reason'] == 'routes_not_built'
    with db:
        db.execute("INSERT INTO canonical_activity_groups(id,group_key,rule_version) VALUES(1,'fixture','fixture')")
        db.execute("INSERT INTO canonical_activity_members VALUES(1,1,'high','fixture'),(1,7,'high','fixture')")
    result = rebuild_routes(db)
    assert result['route_count'] == 3
    assert result['top_five'][0]['rides'] == 3
    assert result == rebuild_routes(db)
    assert track_payload(db,7,200)['member_activity_id'] == 1
    assert track_payload(db,1,200)['segments'] == track_payload(db,7,200)['segments']
    assert track_payload(db,6,200)['reason'] == 'no_visible_track'
    assert track_payload(db,5,200)['reason'] == 'not_supported_ride_type'
    assert track_payload(db,1,400)['reason'] == 'mask_cache_not_current'
    assert track_payload(db,1,400)['segments'] == []
    rebuild_routes(db, mask_m=400)
    assert track_payload(db,1,400)['segments']
    assert not track_payload(db,1,200)['segments']


@pytest.mark.parametrize('fallback', [False, True])
def test_history_collapses_split_canonical_component(hub, tmp_path, monkeypatch, fallback):
    app, db = hub
    monkeypatch.delenv('PERSONAL_HEALTH_HUB_TRACK_MASK_M', raising=False)
    sources = ('garmin_fit', 'intervals_icu', 'strava_export')
    component = [f'{source}:{aid}:1' for aid, source in enumerate(sources, 1)]
    with db:
        for aid, source in enumerate(sources, 1):
            db.execute("UPDATE activities SET source_system=?, start_time_utc='2026-01-01T00:00:00Z' WHERE id=?",
                       (source, aid))
            # Canonical reconciliation treats this component as one session, even
            # though the source rows are still in different physical groups.
            evidence = json.dumps({'ambiguous_component': component[aid:] + component[:aid]})
            db.execute('INSERT INTO canonical_activity_groups(id,group_key,rule_version,status,evidence_json)'
                       " VALUES(?,?, 'reconciliation-v3', 'review_required', ?)", (aid, str(aid), evidence))
            db.execute("INSERT INTO canonical_activity_members VALUES(?,?,'review','ambiguous_unmerged')", (aid, aid))
        if fallback:
            db.execute('DELETE FROM activity_streams WHERE activity_id=1')
            db.execute("UPDATE activity_streams SET values_json='[]' WHERE activity_id=2 AND stream_name='latlng'")
        _ridestream(db, 7, points())  # a genuine second ride, not enough for a comparison

    result = rebuild_routes(db)
    assert result['route_count'] == 3
    assert result['top_five'][0]['rides'] == 2
    assert result == rebuild_routes(db)
    assert db.execute('SELECT track_activity_id FROM route_members WHERE activity_id=1').fetchone()[0] == (3 if fallback else 1)

    register(app, tmp_path)
    with TestClient(app) as client:
        tracks = [client.get(f'/api/activities/{aid}/track', headers=AUTH).json() for aid in (1, 2, 3)]
        assert all(t['member_activity_id'] == 1 and t['route_id'] == 1 for t in tracks)
        assert tracks[0]['segments'] and all(t['segments'] == tracks[0]['segments'] for t in tracks)
        items = client.get('/api/routes/1', headers=AUTH).json()['items']
        assert [item['activity_id'] for item in items] == [7, 1]
        assert all(item['comparison'] is None for item in items)
        assert items[1]['duration_s'] == 310  # GPS fallback must not replace the canonical summary


def test_separate_output_keeps_readonly_source_untouched(hub):
    app, db = hub
    uri = Path(app.state.database.path).as_uri() + '?mode=ro'
    source, output = sqlite3.connect(uri,uri=True), sqlite3.connect(':memory:')
    try:
        assert rebuild_routes(source, output=output)['route_count'] == 3
        assert db.execute("SELECT count(*) FROM sqlite_master WHERE name='routes'").fetchone()[0] == 0
        assert output.execute('SELECT count(*) FROM route_track_cache').fetchone()[0] == 5
    finally:
        source.close(); output.close()


def test_authenticated_track_and_route_history(hub, tmp_path, monkeypatch):
    app, db = hub
    monkeypatch.delenv('PERSONAL_HEALTH_HUB_TRACK_MASK_M', raising=False)
    rebuild_routes(db)
    register(app,tmp_path, wake=lambda c,day: 71 if day == '2026-01-03' else None)
    with TestClient(app) as client:
        for path in ('/api/activities/1/track', '/api/routes/1', '/api/maps/basemap.pmtiles'):
            assert client.get(path).status_code == 401
        assert client.get('/api/activities/999999999999999999999/track',headers=AUTH).status_code == 404
        assert client.get('/api/routes/999',headers=AUTH).status_code == 404
        response = client.get('/api/activities/1/track', headers=AUTH)
        track = response.json()
        assert response.status_code == 200 and 'no-store' in response.headers['cache-control']
        assert track['point_fields'] == FIELDS
        assert track['mask_m'] == 200 and track['route_id'] == 1
        distances = [distance(Point(*p[:2]),points()[0]) for part in track['segments'] for p in part]
        assert min(distances) == pytest.approx(200, abs=.001)
        assert max(distances) == pytest.approx(track_length([points()])-200, abs=.001)
        items = client.get('/api/routes/1', headers=AUTH).json()['items']
        assert [r['activity_id'] for r in items] == [3,2,1]
        assert [r['ef_method'] for r in items] == ['np_per_hr','speed_per_hr','np_per_hr']
        assert items[0]['temperature_c'] == 22.5 and items[0]['wake_energy'] == 71
        assert all(r['recovery_score'] is None and r['tsb'] is None for r in items)
        comparison = items[0]['comparison']
        assert comparison['reference_rides'] == 2
        assert '均速' in comparison['text'] and 'efficiency_factor' not in comparison['metrics']
        assert all(r['comparison'] is None for r in items[1:])
        assert client.get('/api/maps/basemap.pmtiles',headers=AUTH).status_code == 404


def test_pmtiles_authenticated_single_ranges_and_file_gates(hub, tmp_path):
    app, _ = hub
    d = tmp_path/'data'
    d.mkdir(mode=0o700)
    register(app,d)
    path = d/'basemap.pmtiles'
    data = bytearray(127)  # protocol test header; actual Protomaps archive is tested separately
    data[:8], data[99], data[101] = b'PMTiles\x03', 1, 15
    path.write_bytes(data)
    path.chmod(0o600)
    url = '/api/maps/basemap.pmtiles'
    with TestClient(app) as client:
        assert client.head(url).status_code == 401
        head = client.head(url, headers=AUTH)
        assert head.status_code == 200 and head.headers['content-length'] == '127'
        assert head.headers['accept-ranges'] == 'bytes' and head.content == b''
        r = client.get(url,headers={**AUTH,'Range':'bytes=0-16383'})
        assert r.status_code == 206 and r.headers['content-range'] == 'bytes 0-126/127'
        assert r.content == data and r.headers['etag'] == head.headers['etag']
        assert r.headers['cache-control'] == 'private, no-store'
        assert client.get(url,headers=AUTH).status_code == 400
        for value in ('bytes=200-', 'bytes=0-3,6-8', 'bytes=-10','bytes=10-9'):
            r = client.get(url,headers={**AUTH,'Range':value})
            assert r.status_code == 416 and r.headers['content-range'] == 'bytes */127'
        path.chmod(0o644)
        assert client.head(url,headers=AUTH).status_code == 404
        path.chmod(0o600)
        data[101] = 16
        path.write_bytes(data)
        assert client.head(url,headers=AUTH).status_code == 404
        moved = path.rename(d/'moved.pmtiles')
        path.symlink_to(moved)
        assert client.head(url,headers=AUTH).status_code == 404


def test_history_missing_unknown_route(hub):
    _, db = hub
    assert route_payload(db, 1) is None

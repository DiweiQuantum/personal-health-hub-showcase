"""Authenticated read routes and fixed, local-only PMTiles byte serving."""
from __future__ import annotations

import hashlib
import os
import re
import stat
from pathlib import Path

from fastapi import FastAPI, HTTPException, Request, Response

from . import china_coords
from .amap import register_amap_routes
from .routes import MAP_URL, configured_mask_m, route_payload, track_payload

PRIVATE = {'Cache-Control': 'private, no-store', 'Vary': 'Authorization, Cookie, Cf-Access-Jwt-Assertion'}
# PMTiles fetches a header/root directory, leaf directories and tiles in separate ranges.
# Bound each response rather than buffering unbounded requests or implementing multipart.
MAX_RANGE = 16 * 1024**2
SINGLE_RANGE = re.compile(r'bytes=(\d{1,18})-(\d{0,18})', re.ASCII)


def _not_found(detail):
    return HTTPException(status_code=404, detail=detail, headers=PRIVATE)


def _serve_pmtiles(directory, request):
    if directory is None:
        raise _not_found('basemap_unavailable')
    path = directory / 'basemap.pmtiles'
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except OSError:
        raise _not_found('basemap_unavailable') from None
    try:
        f = os.fstat(fd)
        # Fixed filename, owner-only local data, PMTiles v3 vector format, maximum zoom 15.
        if not stat.S_ISREG(f.st_mode) or f.st_uid != os.getuid() or f.st_mode & 0o077:
            raise _not_found('basemap_unavailable')
        header = os.pread(fd, 127, 0)
        if (len(header) != 127 or header[:8] != b'PMTiles\x03' or header[99] != 1 or
                not 0 <= header[100] <= header[101] <= 15):
            raise _not_found('basemap_unavailable')
        headers = {**PRIVATE, 'Accept-Ranges': 'bytes', 'X-Content-Type-Options': 'nosniff',
                   'Cross-Origin-Resource-Policy': 'same-origin',
                   'ETag': '"' + hashlib.sha256(f'{f.st_ino}:{f.st_size}:{f.st_mtime_ns}'.encode()).hexdigest()[:24] + '"'}
        ranges = request.headers.getlist('range')
        if not ranges:
            if request.method != 'HEAD':
                return Response(status_code=400, headers=headers, content='byte range required')
            return Response(media_type='application/octet-stream', headers={**headers, 'Content-Length': str(f.st_size)})
        match = SINGLE_RANGE.fullmatch(ranges[0]) if len(ranges) == 1 else None
        start, stop = (int(match[1]), min(f.st_size - 1, int(match[2])) if match[2] else f.st_size - 1) if match else (-1, -1)
        if not 0 <= start <= stop < f.st_size or stop - start + 1 > MAX_RANGE:
            return Response(status_code=416, headers={**headers, 'Content-Range': f'bytes */{f.st_size}'})
        size = stop - start + 1
        headers.update({'Content-Range': f'bytes {start}-{stop}/{f.st_size}', 'Content-Length': str(size)})
        body = b'' if request.method == 'HEAD' else os.pread(fd, size, start)
        if request.method != 'HEAD' and len(body) != size:
            raise _not_found('basemap_unavailable')
        return Response(body, status_code=206, media_type='application/octet-stream', headers=headers)
    except OSError:
        raise _not_found('basemap_unavailable') from None
    finally:
        os.close(fd)


def register_route_routes(app: FastAPI, reader, read_auth: list, *,
                          map_dir: str | Path | None = None, wake_value_for_date=None) -> None:
    """Register from create_app using the existing read_auth (Access JWT or read token).

    `wake_value_for_date(connection, YYYY-MM-DD)` is an optional read-only P1 adapter.
    `map_dir` must be a local data directory separated from the static app root.
    """
    mask_m = configured_mask_m()
    directory = Path(map_dir).expanduser() if map_dir is not None else None

    @app.get('/api/activities/{activity_id}/track', dependencies=read_auth)
    def track(activity_id: int, response: Response, display: str | None = None):
        payload = track_payload(reader, activity_id, mask_m) if 0 < activity_id < 2**63 else None
        if payload is None:
            raise _not_found('activity_not_found')
        response.headers.update(PRIVATE)
        # for the AMap base map only: the masked segments in GCJ-02, absent for a track AMap cannot show
        shown = china_coords.display_segments(payload['segments']) if display == 'amap' else None
        if shown is not None:
            payload['display_segments'] = shown
        return payload

    @app.get('/api/routes/{route_id}', dependencies=read_auth)
    def history(route_id: int, response: Response):
        payload = route_payload(reader, route_id, wake_value_for_date) if 0 < route_id < 2**63 else None
        if payload is None:
            raise _not_found('route_not_found')
        response.headers.update(PRIVATE)
        return payload

    register_amap_routes(app, read_auth)

    @app.api_route(MAP_URL, methods=['GET', 'HEAD'], dependencies=read_auth, include_in_schema=False)
    def basemap(request: Request):
        return _serve_pmtiles(directory, request)

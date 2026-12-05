"""Private ride geometry. Nothing in this module sends or logs coordinates."""
from __future__ import annotations

import json
import math
from collections import defaultdict
from dataclasses import dataclass

from .l2 import TIME_AXES, _epoch

RADIUS_M = 6_371_008.8
BUFFER_M = 25.0
MIN_COVERAGE = 0.90
SAMPLE_M = 5.0
START_TOLERANCE_M = 100.0
MAX_GAP_S = 30.0
MAX_JUMP_M = 200.0
GPS_NAMES = frozenset({'position_lat', 'position_long', 'latitude', 'longitude', 'latlng'})
METRICS = {
    'power_w': (('power', 'watts'), 0, 2500),
    'heart_rate_bpm': (('heart_rate', 'heartrate'), 25, 250),
    'speed_mps': (('enhanced_speed', 'speed', 'velocity_smooth'), 0, 50),
}
STREAM_NAMES = GPS_NAMES | {'timestamp', 'time'} | {n for names, _, _ in METRICS.values() for n in names}


@dataclass(frozen=True, slots=True)
class Point:
    lon: float
    lat: float
    values: tuple = (None, None, None)


@dataclass(frozen=True, slots=True)
class Stream:
    name: str
    unit: str
    basis: str
    values: list
    payload: int | None


def finite(value, lo=-math.inf, hi=math.inf):
    if isinstance(value, (int, float)) and not isinstance(value, bool) and lo <= value <= hi:
        # Check the range first so arbitrarily large JSON integers never need converting.
        try:
            value = float(value)
        except OverflowError:
            return None
        if math.isfinite(value):
            return value
    return None


def as_stream(row):
    try:
        values = json.loads(row[3])
    except (TypeError, ValueError, RecursionError):
        return None
    return Stream(row[0], row[1], row[2], values, row[4]) if isinstance(values, list) else None


def _delta_lon(lon, origin):
    return (lon - origin + 180) % 360 - 180


def distance(a, b):
    y, x = math.radians(b.lat - a.lat), math.radians(_delta_lon(b.lon, a.lon))
    h = math.sin(y / 2)**2 + math.cos(math.radians(a.lat)) * math.cos(math.radians(b.lat)) * math.sin(x / 2)**2
    return 2 * RADIUS_M * math.asin(min(1, math.sqrt(h)))


def _epoch_value(value):
    try:
        return finite(_epoch(value)) if not isinstance(value, bool) else None
    except (ValueError, OverflowError, OSError):
        return None


def parse_tracks(streams):
    """Decode the first usable format/provenance; never zip unrelated or unequal axes.

    latlng uses provider order [latitude, longitude]. Output uses GeoJSON order.
    Unknown timestamps are acceptable only on ordinal sample axes with no time stream.
    """
    by_name = defaultdict(list)
    for s in streams:
        if s is not None:
            by_name[s.name].append(s)

    def aligned(a, b):
        return a.payload == b.payload and a.basis == b.basis and len(a.values) == len(b.values)

    for lat_name, lon_name in (('position_lat', 'position_long'), ('latitude', 'longitude'), ('latlng', None)):
        for a in by_name[lat_name]:
            if lon_name:
                b = next((b for b in by_name[lon_name] if aligned(a, b)), None)
                if b is None:
                    continue
                pairs = zip(a.values, b.values)
                scale = 180 / 2**31 if lat_name == 'position_lat' else 1
            else:
                pairs = a.values
                scale = 1
            times = None
            for time_name, time_basis, companion in TIME_AXES:
                if a.basis == companion:
                    time = next((t for t in by_name[time_name] if t.payload == a.payload and t.basis == time_basis), None)
                    if time is not None:
                        times = time.values
                        break
            if times is None and a.basis in {'aligned_to_timestamp', 'aligned_timestamp', 'provider_time_stream'}:
                continue
            if times is not None and len(times) != len(a.values):
                continue
            metrics = []
            for names, low, high in METRICS.values():
                m = next((m for n in names for m in by_name[n] if aligned(a, m)), None)
                conversion = 1 / 3.6 if m and m.unit.lower() in {'km/h', 'kmh', 'kph'} else 1
                metrics.append((m, low, high, conversion))

            parts, part, prev_t = [], [], None
            for i, pair in enumerate(pairs):
                lat = lon = None
                if isinstance(pair, (list, tuple)) and len(pair) == 2:
                    lat = finite(pair[0], -90 / scale, 90 / scale)
                    lon = finite(pair[1], -180 / scale, 180 / scale)
                t = _epoch_value(times[i]) if times is not None else None
                if lat is None or lon is None or (times is not None and t is None):
                    part, prev_t = [], None
                    continue
                vals = []
                for m, lo, hi, conv in metrics:
                    number = finite(m.values[i], lo / conv, hi / conv) if m else None
                    vals.append(None if number is None else number * conv)
                p = Point(lon * scale, lat * scale, tuple(vals))
                if part and (distance(part[-1], p) > MAX_JUMP_M or
                             (t is not None and prev_t is not None and not 0 < t - prev_t <= MAX_GAP_S)):
                    part = []
                if not part:
                    parts.append(part)
                if not part or (p.lon, p.lat) != (part[-1].lon, part[-1].lat):
                    part.append(p)
                prev_t = t
            parts = [p for p in parts if len(p) >= 2]
            if parts:
                return parts
    return []


def project(origin, p):
    factor = math.pi / 180 * RADIUS_M
    return (_delta_lon(p.lon, origin.lon) * math.cos(math.radians(origin.lat)) * factor,
            (p.lat - origin.lat) * factor)


def _edges(parts):
    return ((a, b) for part in parts for a, b in zip(part, part[1:]))


def track_length(parts):
    return math.fsum(distance(a, b) for a, b in _edges(parts))


def _interpolate(a, b, t):
    if t <= 0:
        return a
    if t >= 1:
        return b
    return Point(_delta_lon(a.lon + _delta_lon(b.lon, a.lon) * t, 0), a.lat + (b.lat - a.lat) * t)


def _dist2(x, y, a, b):
    dx, dy = b[0] - a[0], b[1] - a[1]
    d2 = dx*dx + dy*dy
    t = max(0, min(1, ((x - a[0])*dx + (y - a[1])*dy) / d2)) if d2 else 0
    return (x - a[0] - t*dx)**2 + (y - a[1] - t*dy)**2


def _simplify(part, tolerance_m):
    xy = [project(part[0], p) for p in part]
    keep = [0, len(part) - 1]
    # Keep color samples along straight sections as well as geometry vertices.
    last = 0
    for i in range(1, len(part) - 1):
        if math.dist(xy[last], xy[i]) >= 50 and any(v is not None for v in part[i].values):
            keep.append(i)
            last = i
    keep.sort()
    stack = list(zip(keep, keep[1:]))
    while stack:
        left, right = stack.pop()
        if right - left < 2:
            continue
        error, i = max((_dist2(*xy[i], xy[left], xy[right]), i) for i in range(left + 1, right))
        if error > tolerance_m**2:
            keep.append(i)
            stack.extend(((left, i), (i, right)))
    return [part[i] for i in sorted(keep)]


def masked_track(parts, mask_m, tolerance_m=5):
    """Crop along cumulative observed track length before simplifying. No gap is drawn."""
    stop = track_length(parts) - mask_m
    if stop <= mask_m:
        return []
    offset, output = 0.0, []
    for part in parts:
        visible = []
        for a, b in zip(part, part[1:]):
            length = distance(a, b)
            if length <= 0:
                continue
            lo, hi = max(mask_m, offset), min(stop, offset + length)
            if hi > lo:
                p, q = _interpolate(a, b, (lo - offset) / length), _interpolate(a, b, (hi - offset) / length)
                if not visible:
                    visible.append(p)
                visible.append(q)
            offset += length
        if len(visible) >= 2:
            # Do not connect across the date line in the browser's unwrapped map.
            pieces = [[visible[0]]]
            for p in visible[1:]:
                if abs(p.lon - pieces[-1][-1].lon) > 180:
                    pieces.append([])
                pieces[-1].append(p)
            output.extend([[p.lon, p.lat, *p.values] for p in _simplify(piece, tolerance_m)]
                          for piece in pieces if len(piece) >= 2)
    return output


class Line:
    """Projected line with a grid index over buffered edges for distance queries."""
    def __init__(self, parts, origin):
        xy = [[project(origin, p) for p in part] for part in parts]
        self.edges = list((a, b) for a, b in _edges(xy) if a != b)
        xs, ys = zip(*(p for part in xy for p in part))
        self.bounds = (min(xs), min(ys), max(xs), max(ys))
        self.grid = defaultdict(list)
        for a, b in self.edges:
            dx, dy = b[0] - a[0], b[1] - a[1]
            length = math.hypot(dx, dy)
            edge = a, b, dx/length, dy/length
            def indices(u, v):
                return range(math.floor((min(u, v) - BUFFER_M) / BUFFER_M),
                             math.floor((max(u, v) + BUFFER_M) / BUFFER_M) + 1)
            for x in indices(a[0], b[0]):
                for y in indices(a[1], b[1]):
                    self.grid[x, y].append(edge)

    def directed_coverage(self, target):
        """Length-weighted midpoint quadrature (≤5 m), counting forward tangent coverage."""
        covered = total = 0.0
        for a, b in self.edges:
            dx, dy = b[0] - a[0], b[1] - a[1]
            length = math.hypot(dx, dy)
            total += length
            pieces = math.ceil(length / SAMPLE_M)
            for i in range(pieces):
                t = (i + 0.5) / pieces
                x, y = a[0] + t*dx, a[1] + t*dy
                neighbors = target.grid.get((math.floor(x / BUFFER_M), math.floor(y / BUFFER_M)), ())
                if any(dx*ux + dy*uy > 0 and _dist2(x, y, p, q) <= BUFFER_M**2 for p, q, ux, uy in neighbors):
                    covered += length / pieces
        return min(1.0, covered / total) if total else 0.0


class RouteShape:
    def __init__(self, parts):
        self.start, self.end = parts[0][0], parts[-1][-1]
        self.line = Line(parts, self.start)

    def matches(self, parts):
        if (distance(self.start, parts[0][0]) > START_TOLERANCE_M or
                distance(self.end, parts[-1][-1]) > START_TOLERANCE_M):
            return False
        line = Line(parts, self.start)
        x0, y0, x1, y1 = self.line.bounds
        a0, b0, a1, b1 = line.bounds
        if a0 > x1 + BUFFER_M or b0 > y1 + BUFFER_M or a1 < x0 - BUFFER_M or b1 < y0 - BUFFER_M:
            return False
        return (line.directed_coverage(self.line) >= MIN_COVERAGE and
                self.line.directed_coverage(line) >= MIN_COVERAGE)

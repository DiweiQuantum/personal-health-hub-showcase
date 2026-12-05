"""WGS-84 -> GCJ-02, for drawing tracks on AMap's base map.

Conversion: the widely published approximation of the GCJ-02 offset (Krasovsky 1940 ellipsoid constants), as in the
open-source "eviltransform" library (github.com/googollee/eviltransform, MIT); no code was copied from a vendor.
Which tracks: AMap draws all of China in GCJ-02, Hong Kong, Macau and Taiwan included (checked on the real JS API on
2026-11-25 with public landmarks: converted positions land on them, raw WGS-84 ones about 500 m off), and with a
personal key it has no map abroad. So a track wholly inside the China area below is converted and drawn on AMap;
any other track is not drawn on AMap at all (the page shows its lines or the local base map). The area is a plain
rectangle: a ride in a neighbouring country inside it would get an empty AMap background.
"""
from __future__ import annotations

import math

A, EE = 6378245.0, 0.00669342162296594323          # semi-major axis, eccentricity squared
CHINA_AREA = (73.4, 17.9, 135.1, 53.6)             # west, south, east, north


def _shift(x: float, y: float) -> tuple[float, float]:
    xy, abs_x = x * y, math.sqrt(abs(x))
    base = (20.0 * math.sin(6.0 * x * math.pi) + 20.0 * math.sin(2.0 * x * math.pi)) * 2.0 / 3.0
    d_lat = -100.0 + 2.0 * x + 3.0 * y + 0.2 * y * y + 0.1 * xy + 0.2 * abs_x + base
    d_lat += (20.0 * math.sin(y * math.pi) + 40.0 * math.sin(y / 3.0 * math.pi)) * 2.0 / 3.0
    d_lat += (160.0 * math.sin(y / 12.0 * math.pi) + 320 * math.sin(y * math.pi / 30.0)) * 2.0 / 3.0
    d_lon = 300.0 + x + 2.0 * y + 0.1 * x * x + 0.1 * xy + 0.1 * abs_x + base
    d_lon += (20.0 * math.sin(x * math.pi) + 40.0 * math.sin(x / 3.0 * math.pi)) * 2.0 / 3.0
    d_lon += (150.0 * math.sin(x / 12.0 * math.pi) + 300.0 * math.sin(x / 30.0 * math.pi)) * 2.0 / 3.0
    return d_lat, d_lon


def wgs84_to_gcj02(lon: float, lat: float) -> tuple[float, float]:
    """The offset formula itself; the caller decides whether the point is in the mainland."""
    d_lat, d_lon = _shift(lon - 105.0, lat - 35.0)
    rad = lat / 180.0 * math.pi
    magic = 1 - EE * math.sin(rad) ** 2
    root = math.sqrt(magic)
    d_lat = (d_lat * 180.0) / ((A * (1 - EE)) / (magic * root) * math.pi)
    d_lon = (d_lon * 180.0) / (A / root * math.cos(rad) * math.pi)
    return lon + d_lon, lat + d_lat


def on_amap(lon: float, lat: float) -> bool:
    west, south, east, north = CHINA_AREA
    return west <= lon <= east and south <= lat <= north


def display_segments(segments: list) -> list | None:
    """The track converted for AMap (first two values of each point; the rest is kept), or None when any point is
    outside the area AMap can show. Every point is shifted by the same rule, so a line stays continuous."""
    if not all(on_amap(point[0], point[1]) for segment in segments for point in segment):
        return None
    out = []
    for segment in segments:
        part = []
        for point in segment:
            lon, lat = wgs84_to_gcj02(point[0], point[1])
            part.append([round(lon, 6), round(lat, 6), *point[2:]])
        out.append(part)
    return out

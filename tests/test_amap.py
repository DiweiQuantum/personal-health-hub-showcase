"""AMap support: coordinate conversion, which tracks are drawn, config, the sandboxed frame."""
import math

import pytest
from fastapi import Depends, FastAPI, Header, HTTPException
from fastapi.testclient import TestClient

from app.hubanalytics import amap, china_coords as C

KEY, CODE = "synthetickey0123456789", "syntheticcode9876543210"
# (wgs lat, wgs lon, gcj lat, gcj lon): published eviltransform reference values (Shanghai, Shenzhen, Beijing)
REFERENCE = [(31.1774276, 121.5272106, 31.17530398364597, 121.531541859215),
             (22.543847, 113.912316, 22.540796131694766, 113.9171764808363),
             (39.911954, 116.377817, 39.91334545536069, 116.38404722455657)]


@pytest.fixture
def key_file(tmp_path, monkeypatch):
    path = tmp_path / "amap.env"
    path.write_text(f"# comment\nAMAP_JS_KEY={KEY}\nexport AMAP_SECURITY_JS_CODE='{CODE}'\n")
    path.chmod(0o600)
    monkeypatch.setenv("PERSONAL_HEALTH_HUB_AMAP_ENV", str(path))
    return path


def metres(a, b):
    return math.hypot((a[0] - b[0]) * 111320 * math.cos(math.radians(a[1])), (a[1] - b[1]) * 110540)


@pytest.mark.parametrize("lat,lon,glat,glon", REFERENCE)
def test_conversion_matches_reference_values(lat, lon, glat, glon):
    got = C.wgs84_to_gcj02(lon, lat)
    assert got == pytest.approx((glon, glat), abs=1e-6) and 100 < metres((lon, lat), got) < 900


@pytest.mark.parametrize("name,lon,lat", [("Shenzhen", 114.0579, 22.5431), ("Hong Kong", 114.1694, 22.3193), ("Shanghai", 121.4737, 31.2304),
                                          ("Macau", 113.5439, 22.1987), ("Taipei", 121.5654, 25.0330)])
def test_all_of_china_is_converted_for_amap(name, lon, lat):
    shown = C.display_segments([[[lon, lat, 7], [lon + .001, lat, 8]]])
    assert shown[0][0][2] == 7 and 100 < metres((lon, lat), shown[0][0]) < 900


@pytest.mark.parametrize("lon,lat", [(-0.1235, 51.504), (139.7454, 35.6586), (151.2093, -33.8688), (-122.4, 37.8)])
def test_a_track_amap_cannot_show_is_not_offered(lon, lat):
    assert C.display_segments([[[lon, lat], [lon + .001, lat]]]) is None
    assert C.display_segments([[[114.05, 22.5], [114.05, 22.501]], [[lon, lat], [lon + .001, lat]]]) is None


def test_crossing_the_border_stays_one_continuous_line():
    track = [[114.05, 22.49 + i * 0.001, 200 + i] for i in range(40)]              # Hong Kong side north into Shenzhen
    shown = C.display_segments([track])
    assert len(shown) == 1 and len(shown[0]) == len(track)
    assert max(metres(a, b) for a, b in zip(shown[0], shown[0][1:])) < 130


def test_credentials_need_an_owner_only_complete_file(key_file, monkeypatch):
    assert amap.credentials() == (KEY, CODE)
    key_file.chmod(0o644)
    assert amap.credentials() is None
    key_file.chmod(0o600)
    key_file.write_text(f"AMAP_JS_KEY={KEY}\n")
    assert amap.credentials() is None
    monkeypatch.setenv("PERSONAL_HEALTH_HUB_AMAP_ENV", str(key_file) + ".absent")
    assert amap.credentials() is None


def client():
    def auth(authorization: str | None = Header(None)):
        if authorization != "Bearer synthetic":
            raise HTTPException(401)
    app = FastAPI()
    amap.register_amap_routes(app, [Depends(auth)])
    return TestClient(app)


SIGNED = {"Authorization": "Bearer synthetic"}


def test_frame_page_is_sandboxed_and_loads_nothing_but_amap():
    assert client().get("/map-frame").status_code == 401
    reply = client().get("/map-frame", headers=SIGNED)
    policy = reply.headers["content-security-policy"]
    assert reply.status_code == 200 and policy.startswith("sandbox allow-scripts;") and "allow-same-origin" not in policy
    assert "frame-ancestors 'self'" in policy and "no-store" in reply.headers["cache-control"]
    import re as regex
    assert set(regex.findall(r"https://[^\"'`?\s$]+", reply.text)) == {"https://webapi.amap.com/maps"}
    assert "src=" not in reply.text.split("<script>")[0] and "fetch(" not in reply.text and "serviceHost" not in reply.text


def test_unconfigured_degrades_and_the_pair_needs_sign_in():
    c = client()
    assert c.get("/api/maps/config").status_code == 401
    got = c.get("/api/maps/config", headers=SIGNED).json()
    assert (got["configured"], got["key"], got["security_code"], got["reason"]) == (False, None, None, "amap_key_missing")


def test_configured_gives_the_pair_only_to_a_signed_in_page_and_never_caches_it(key_file, caplog, capsys):
    caplog.set_level("DEBUG")
    c = client()
    denied = c.get("/api/maps/config")
    assert denied.status_code == 401 and KEY not in denied.text and CODE not in denied.text
    reply = c.get("/api/maps/config", headers=SIGNED)
    assert (reply.json()["key"], reply.json()["security_code"], reply.json()["version"]) == (KEY, CODE, "2.0")
    assert reply.headers["cache-control"] == "private, no-store"
    assert CODE not in c.get("/map-frame", headers=SIGNED).text
    assert c.get("/_AMapService/v3/x", headers=SIGNED).status_code == 404            # no proxy of any kind
    printed = capsys.readouterr()
    assert not any(secret in text for secret in (KEY, CODE) for text in (caplog.text, printed.out, printed.err))


def test_only_the_map_code_handles_the_pair_and_nothing_stores_it():
    web = amap.Path(amap.__file__).resolve().parents[1] / "web"
    users = {p.name for p in web.rglob("*.js") if "security_code" in p.read_text() or "securityCode" in p.read_text()}
    assert users == {"ride-map.js"}
    widget = (web / "components/ride-map/ride-map.js").read_text()
    assert "localStorage" not in widget and "sessionStorage" not in widget and "console." not in widget

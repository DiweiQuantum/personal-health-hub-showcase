"""AMap (Gaode) JS API 2.0 support: the web key and security code for the signed-in map frame.

The two values live in an owner-only file (never Dropbox or Git), read on request so that adding it needs no restart:
  ~/Library/Application Support/PersonalHealthHub/hub/secrets/amap.env   (PERSONAL_HEALTH_HUB_AMAP_ENV overrides)
      AMAP_JS_KEY=...
      AMAP_SECURITY_JS_CODE=...
AMap's script never runs in a health page: it runs in /map-frame, a sandboxed frame without an origin. Both values are
given only to a signed-in page (no-store), which posts them to that frame; the frame uses AMap's plain
window._AMapSecurityConfig = {securityJsCode} form and talks to AMap directly. This is a deliberate choice for a
single-user private site (2026-11-25): a server proxy would have needed a public path past the sign-in, and the worst
case of a leaked pair is someone using up the free quota. Nothing here logs a key or a code.
"""
from __future__ import annotations

import os
import re
import stat
from pathlib import Path

from fastapi import FastAPI, Response

DEFAULT_FILE = "~/Library/Application Support/PersonalHealthHub/hub/secrets/amap.env"
VERSION = "2.0"
FRAME_PATH = "/map-frame"
FRAME_FILE = Path(__file__).with_name("amap_frame.html")
# sandbox in the header too, so the page has no origin even when opened directly
FRAME_HEADERS = {"Content-Security-Policy": "sandbox allow-scripts; frame-ancestors 'self'; object-src 'none'; base-uri 'none'",
                 "X-Content-Type-Options": "nosniff", "Cache-Control": "private, no-store"}
VALUE = re.compile(r"[A-Za-z0-9_\-]{8,128}", re.ASCII)
PRIVATE = {"Cache-Control": "private, no-store", "Vary": "Authorization, Cookie, Cf-Access-Jwt-Assertion"}


def credentials() -> tuple[str, str] | None:
    """(web key, security code), or None when the file is missing, not owner-only or incomplete."""
    path = Path(os.environ.get("PERSONAL_HEALTH_HUB_AMAP_ENV") or DEFAULT_FILE).expanduser()
    try:
        fd = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | os.O_NONBLOCK)
        try:
            info = os.fstat(fd)
            if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077 or info.st_size > 4096:
                return None
            text = os.read(fd, 4096).decode("utf-8-sig")
        finally:
            os.close(fd)
    except (OSError, UnicodeError):
        return None
    values = {}
    for line in text.splitlines():
        name, sep, value = line.strip().removeprefix("export ").partition("=")
        if sep:
            values[name.strip()] = value.strip().strip("\"'")
    key, code = values.get("AMAP_JS_KEY", ""), values.get("AMAP_SECURITY_JS_CODE", "")
    return (key, code) if VALUE.fullmatch(key) and VALUE.fullmatch(code) and key != code else None


def register_amap_routes(app: FastAPI, read_auth: list) -> None:
    @app.get("/api/maps/config", dependencies=read_auth)
    def config(response: Response):
        response.headers.update(PRIVATE)
        found = credentials()
        ready = found is not None
        return {"provider": "amap", "configured": ready, "version": VERSION, "frame": FRAME_PATH,
                "key": found[0] if ready else None, "security_code": found[1] if ready else None,
                "reason": None if ready else "amap_key_missing"}

    @app.get(FRAME_PATH, dependencies=read_auth, include_in_schema=False)      # fixed page; signed-in like the rest
    def frame():
        return Response(FRAME_FILE.read_bytes(), media_type="text/html; charset=utf-8", headers=FRAME_HEADERS)

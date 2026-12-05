"""Cloudflare Access user-login JWT as an alternative to the read token (for the browser UI).

When a browser user signs in through Cloudflare Access, every request reaching the origin carries
Cf-Access-Jwt-Assertion, an RS256 JWT signed by the team's Access keys. The hub accepts it in place
of the read token when ALL of these hold:
  * header alg == RS256 and kid is one of the team's current keys
    (https://<team_domain>/cdn-cgi/access/certs, cached 1 h, refetched at most once a minute on an
    unknown kid);
  * the RSA PKCS#1 v1.5 / SHA-256 signature verifies (pure Python, no extra dependency);
  * aud contains the configured application AUD tag; iss == https://<team_domain>;
  * exp is in the future and nbf / iat not in the future (60 s leeway);
  * the token has an email (service-token JWTs have none) that is on the allow list.
Configuration (owner-only file, never in Dropbox or Git): hub/secrets/access-jwt.json
  {"team_domain": "<team>.cloudflareaccess.com", "aud": "<application AUD tag>", "emails": ["..."]}
Without the file the feature is off and only the read token works.
"""
from __future__ import annotations

import base64
import hashlib
import json
import os
import stat
import threading
import time
import urllib.request
from pathlib import Path
from typing import Any, Callable

LEEWAY_S = 60
CERT_TTL_S = 3600
REFETCH_MIN_S = 60
# DER prefix of DigestInfo for SHA-256 (RFC 8017, section 9.2 note 1)
SHA256_PREFIX = bytes.fromhex("3031300d060960864801650304020105000420")


class AccessDenied(Exception):
    """Reason code (safe to return to the client)."""


def b64url(data: str) -> bytes:
    return base64.urlsafe_b64decode(data + "=" * (-len(data) % 4))


def rsa_pkcs1v15_sha256_verify(n: int, e: int, message: bytes, signature: bytes) -> bool:
    k = (n.bit_length() + 7) // 8
    if len(signature) != k:
        return False
    s = int.from_bytes(signature, "big")
    if s >= n:
        return False
    em = pow(s, e, n).to_bytes(k, "big")
    digest_info = SHA256_PREFIX + hashlib.sha256(message).digest()
    expected = b"\x00\x01" + b"\xff" * (k - len(digest_info) - 3) + b"\x00" + digest_info
    return len(expected) == k and em == expected


def load_config(path: Path) -> dict[str, Any] | None:
    try:
        fd = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
    except FileNotFoundError:
        return None
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or stat.S_IMODE(info.st_mode) != 0o600:
            raise ValueError("access_config_unsafe_permissions")
        config = json.loads(os.read(fd, 65536))
    finally:
        os.close(fd)
    team, aud, emails = config.get("team_domain"), config.get("aud"), config.get("emails")
    if not (isinstance(team, str) and team.endswith(".cloudflareaccess.com") and isinstance(aud, str) and aud
            and isinstance(emails, list) and emails and all(isinstance(m, str) and "@" in m for m in emails)):
        raise ValueError("access_config_incomplete")
    return {"team_domain": team, "aud": aud, "emails": {m.strip().lower() for m in emails}}


def fetch_certs(team_domain: str) -> list[dict]:
    with urllib.request.urlopen(f"https://{team_domain}/cdn-cgi/access/certs", timeout=10) as response:
        return json.loads(response.read(1_000_000)).get("keys", [])


class AccessVerifier:
    def __init__(self, config: dict[str, Any], fetch: Callable[[str], list[dict]] = fetch_certs,
                 clock: Callable[[], float] = time.time):
        self.config, self.fetch, self.clock = config, fetch, clock
        self.keys: dict[str, tuple[int, int]] = {}
        self.fetched_at = 0.0
        self.lock = threading.Lock()

    def _refresh(self, force: bool) -> None:
        now = self.clock()
        if not force and self.keys and now - self.fetched_at < CERT_TTL_S:
            return
        if force and now - self.fetched_at < REFETCH_MIN_S:
            return
        keys = {}
        for key in self.fetch(self.config["team_domain"]):
            if key.get("kty") == "RSA" and key.get("kid") and key.get("n") and key.get("e"):
                keys[key["kid"]] = (int.from_bytes(b64url(key["n"]), "big"), int.from_bytes(b64url(key["e"]), "big"))
        self.keys, self.fetched_at = keys, now

    def _key(self, kid: str) -> tuple[int, int]:
        with self.lock:
            try:
                self._refresh(force=False)
                if kid not in self.keys:
                    self._refresh(force=True)
            except Exception:
                if not self.keys:
                    raise AccessDenied("access_certs_unavailable") from None
        if kid not in self.keys:
            raise AccessDenied("access_jwt_unknown_key")
        return self.keys[kid]

    def verify(self, token: str) -> str:
        """Returns the verified email, or raises AccessDenied."""
        try:
            header_b64, payload_b64, signature_b64 = token.split(".")
            header, payload = json.loads(b64url(header_b64)), json.loads(b64url(payload_b64))
            signature = b64url(signature_b64)
        except (ValueError, TypeError):
            raise AccessDenied("access_jwt_malformed") from None
        if not isinstance(header, dict) or header.get("alg") != "RS256" or not isinstance(payload, dict):
            raise AccessDenied("access_jwt_bad_algorithm")
        n, e = self._key(str(header.get("kid", "")))
        if not rsa_pkcs1v15_sha256_verify(n, e, f"{header_b64}.{payload_b64}".encode(), signature):
            raise AccessDenied("access_jwt_bad_signature")
        now = self.clock()
        aud = payload.get("aud")
        if self.config["aud"] not in (aud if isinstance(aud, list) else [aud]):
            raise AccessDenied("access_jwt_wrong_audience")
        if payload.get("iss") != f"https://{self.config['team_domain']}":
            raise AccessDenied("access_jwt_wrong_issuer")
        exp = payload.get("exp")
        if not isinstance(exp, (int, float)) or exp + LEEWAY_S < now:
            raise AccessDenied("access_jwt_expired")
        for claim in ("nbf", "iat"):
            value = payload.get(claim)
            if isinstance(value, (int, float)) and value - LEEWAY_S > now:
                raise AccessDenied("access_jwt_not_yet_valid")
        email = str(payload.get("email") or "").strip().lower()
        if not email:
            raise AccessDenied("access_jwt_no_email")
        if email not in self.config["emails"]:
            raise AccessDenied("access_email_not_allowed")
        return email


def verifier_from_environment() -> AccessVerifier | None:
    path = Path(os.environ.get("PERSONAL_HEALTH_HUB_ACCESS_CONFIG",
                               "~/Library/Application Support/PersonalHealthHub/hub/secrets/access-jwt.json")).expanduser()
    config = load_config(path)
    return AccessVerifier(config) if config else None

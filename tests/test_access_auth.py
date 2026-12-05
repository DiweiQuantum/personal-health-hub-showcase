"""Cloudflare Access JWT verification (2026-11-22). Real RSA signatures from the system openssl."""
import base64
import json
import os
import shutil
import subprocess
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app.access_auth import AccessDenied, AccessVerifier, load_config, rsa_pkcs1v15_sha256_verify
from app.main import create_app

OPENSSL = shutil.which("openssl")
pytestmark = pytest.mark.skipif(OPENSSL is None, reason="openssl not installed")
TEAM, AUD, READ = "team.cloudflareaccess.com", "aud-tag-123", "r" * 43
NOW = 1_800_000_000


def b64u(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


@pytest.fixture(scope="module")
def key(tmp_path_factory):
    d = tmp_path_factory.mktemp("rsa")
    pem = d / "k.pem"
    subprocess.run([OPENSSL, "genrsa", "-out", str(pem), "2048"], check=True, capture_output=True)
    modulus = subprocess.run([OPENSSL, "rsa", "-in", str(pem), "-noout", "-modulus"], check=True,
                             capture_output=True, text=True).stdout.strip().split("=", 1)[1]
    n = int(modulus, 16)
    return pem, n


def sign(pem: Path, data: bytes) -> bytes:
    return subprocess.run([OPENSSL, "dgst", "-sha256", "-sign", str(pem)], input=data, check=True, capture_output=True).stdout


def token(pem, *, kid="k1", alg="RS256", **claims) -> str:
    payload = {"aud": [AUD], "iss": f"https://{TEAM}", "exp": NOW + 600, "iat": NOW - 10, "email": "Me@Example.com", **claims}
    payload = {k: v for k, v in payload.items() if v is not None}
    h = b64u(json.dumps({"alg": alg, "kid": kid}).encode())
    p = b64u(json.dumps(payload).encode())
    return f"{h}.{p}.{b64u(sign(pem, f'{h}.{p}'.encode()))}"


@pytest.fixture
def verifier(key):
    pem, n = key
    calls = []

    def fetch(team):
        calls.append(team)
        return [{"kty": "RSA", "kid": "k1", "n": b64u(n.to_bytes(256, "big")), "e": b64u((65537).to_bytes(3, "big"))}]

    v = AccessVerifier({"team_domain": TEAM, "aud": AUD, "emails": {"me@example.com"}}, fetch=fetch, clock=lambda: NOW)
    v.calls = calls
    return v


def test_rsa_verify_matches_openssl(key):
    pem, n = key
    msg = b"hello access"
    sig = sign(pem, msg)
    assert rsa_pkcs1v15_sha256_verify(n, 65537, msg, sig)
    assert not rsa_pkcs1v15_sha256_verify(n, 65537, msg + b"!", sig)
    assert not rsa_pkcs1v15_sha256_verify(n, 65537, msg, sig[:-1] + bytes([sig[-1] ^ 1]))


def test_valid_token_and_each_rejection(key, verifier):
    pem, _ = key
    assert verifier.verify(token(pem)) == "me@example.com"                       # email match is case-insensitive
    cases = [
        (token(pem, aud=["other"]), "access_jwt_wrong_audience"),
        (token(pem, iss="https://evil.cloudflareaccess.com"), "access_jwt_wrong_issuer"),
        (token(pem, exp=NOW - 120), "access_jwt_expired"),
        (token(pem, nbf=NOW + 300), "access_jwt_not_yet_valid"),
        (token(pem, email=None, common_name="service-token-id"), "access_jwt_no_email"),
        (token(pem, email="someone@else.com"), "access_email_not_allowed"),
        (token(pem, alg="none"), "access_jwt_bad_algorithm"),
        ("not.a.jwt", "access_jwt_malformed"),
    ]
    for tok, reason in cases:
        with pytest.raises(AccessDenied, match=reason):
            verifier.verify(tok)
    good = token(pem)
    h, p, s = good.split(".")
    forged = b64u(json.dumps({"aud": [AUD], "iss": f"https://{TEAM}", "exp": NOW + 600, "email": "me@example.com",
                              "extra": 1}).encode())
    with pytest.raises(AccessDenied, match="access_jwt_bad_signature"):
        verifier.verify(f"{h}.{forged}.{s}")


def test_unknown_kid_refetches_once_then_rejects(key, verifier):
    pem, _ = key
    verifier.verify(token(pem))
    assert len(verifier.calls) == 1
    with pytest.raises(AccessDenied, match="access_jwt_unknown_key"):
        verifier.verify(token(pem, kid="k2"))
    with pytest.raises(AccessDenied, match="access_jwt_unknown_key"):
        verifier.verify(token(pem, kid="k3"))
    assert len(verifier.calls) == 1            # forced refetch limited to once a minute (clock is frozen)


def test_certs_unavailable_fails_closed(key):
    pem, _ = key
    v = AccessVerifier({"team_domain": TEAM, "aud": AUD, "emails": {"me@example.com"}},
                       fetch=lambda team: (_ for _ in ()).throw(OSError("down")), clock=lambda: NOW)
    with pytest.raises(AccessDenied, match="access_certs_unavailable"):
        v.verify(token(pem))


def test_load_config_guards(tmp_path):
    assert load_config(tmp_path / "none.json") is None
    path = tmp_path / "a.json"
    path.write_text(json.dumps({"team_domain": TEAM, "aud": AUD, "emails": ["Me@Example.com"]}))
    os.chmod(path, 0o644)
    with pytest.raises(ValueError, match="unsafe_permissions"):
        load_config(path)
    os.chmod(path, 0o600)
    assert load_config(path)["emails"] == {"me@example.com"}
    path.write_text(json.dumps({"team_domain": "evil.example.com", "aud": AUD, "emails": ["a@b.c"]}))
    with pytest.raises(ValueError, match="incomplete"):
        load_config(path)


def test_app_accepts_jwt_or_bearer(tmp_path, key, verifier):
    pem, _ = key
    app = create_app(tmp_path / "hub.sqlite3", read_token=READ, access_verifier=verifier)
    client = TestClient(app)
    assert client.get("/api/coach/config", headers={"Cf-Access-Jwt-Assertion": token(pem)}).status_code == 200
    bad = client.get("/api/coach/config", headers={"Cf-Access-Jwt-Assertion": token(pem, email="x@y.z")})
    assert bad.status_code == 401 and bad.json() == {"detail": "access_email_not_allowed"}
    assert client.get("/api/coach/config", headers={"Authorization": f"Bearer {READ}"}).status_code == 200
    # a bad JWT next to a good bearer still passes on the bearer
    assert client.get("/api/coach/config", headers={"Cf-Access-Jwt-Assertion": "x.y.z",
                                                    "Authorization": f"Bearer {READ}"}).status_code == 200
    plain = client.get("/api/coach/config")
    assert plain.status_code == 401 and plain.json() == {"detail": "unauthorized"}
    assert client.get("/health").status_code == 200
    app.state.database.close()


def test_without_config_jwt_is_ignored(tmp_path, key):
    pem, _ = key
    app = create_app(tmp_path / "hub.sqlite3", read_token=READ)
    client = TestClient(app)
    assert client.get("/api/coach/config", headers={"Cf-Access-Jwt-Assertion": token(pem)}).status_code == 401
    app.state.database.close()

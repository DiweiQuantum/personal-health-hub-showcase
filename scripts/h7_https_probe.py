"""Synthetic-only H7 probe. Run only after staging Cloudflare approval.

Credentials are read from the environment, never arguments or output. HTTPS
trust and hostname verification use Python's default SSL context. No redirects.
"""
import base64
import hashlib
import json
import os
import sys
import urllib.error
import urllib.request
import uuid

URL = "https://health-staging.example.com/api/v1/healthkit/raw-batches"


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def main():
    names = ("CF_ACCESS_CLIENT_ID", "CF_ACCESS_CLIENT_SECRET", "HEALTHKIT_INGESTION_TOKEN")
    if any(not os.environ.get(name) for name in names):
        print("Missing staging credentials in environment", file=sys.stderr)
        return 2
    opener = urllib.request.build_opener(NoRedirect())
    record = {"schemaVersion": 1, "id": str(uuid.uuid4()),
              "typeID": "HKQuantityTypeIdentifierBloodGlucose", "kind": "quantity",
              "part": 0, "recordVersion": 1, "snapshotHash": "b" * 64,
              "snapshotParts": 1, "start": 1700000000.0, "end": 1700000001.0,
              "value": 95.0, "canonicalUnit": "mg/dL", "metadata": {},
              "attributes": {}, "points": [], "deleted": False, "privateLocation": False}
    raw = json.dumps([record], separators=(",", ":")).encode()
    request_id = str(uuid.uuid4())
    digest = hashlib.sha256(raw).hexdigest()
    envelope = {"schema_version": 1, "request_id": request_id,
                "payload_sha256": digest, "payload_base64": base64.b64encode(raw).decode()}
    headers = {"Content-Type": "application/json", "X-Request-ID": request_id,
               "X-HealthKit-Token": os.environ[names[2]],
               "CF-Access-Client-Id": os.environ[names[0]],
               "CF-Access-Client-Secret": os.environ[names[1]]}

    def post(body, hdr):
        req = urllib.request.Request(URL, data=json.dumps(body).encode(), headers=hdr, method="POST")
        try:
            with opener.open(req, timeout=15) as response:
                return response.status, response.read(8193)
        except urllib.error.HTTPError as exc:
            return exc.code, exc.read(8193)

    try:
        status, _ = post(envelope, {"Content-Type": "application/json", "X-Request-ID": request_id})
        if status not in (401, 403):
            raise ValueError("missing Access credentials not rejected with 401/403")
        status, _ = post(envelope, {**headers, "X-HealthKit-Token": "invalid-synthetic-credential"})
        if status != 401:
            raise ValueError("wrong origin credential did not return 401")
        status, body = post(envelope, headers)
        expected = {"request_id": request_id, "payload_sha256": digest, "received": 1, "committed": True}
        if status != 200 or json.loads(body) != expected:
            raise ValueError("initial ACK mismatch")
        status, body = post(envelope, headers)
        if status != 200 or json.loads(body) != expected:
            raise ValueError("replay ACK mismatch")
        changed = raw + b" "
        conflict = {**envelope, "payload_sha256": hashlib.sha256(changed).hexdigest(),
                    "payload_base64": base64.b64encode(changed).decode()}
        if post(conflict, headers)[0] != 409:
            raise ValueError("request-id conflict did not return 409")
        bad = {**envelope, "payload_sha256": "0" * 64}
        if post(bad, headers)[0] != 422:
            raise ValueError("invalid digest did not return 422")
    except (OSError, ValueError, urllib.error.URLError):
        print("H7 probe failed; check staging/TLS/Access configuration without logging credentials", file=sys.stderr)
        return 1
    print("H7 synthetic HTTPS: TLS, Access, origin, ACK, replay, 409 and 422 passed")
    print("Disconnect/reconnect and server restart durability require separate controlled tests")
    return 0


if __name__ == "__main__":
    sys.exit(main())
